use crate::codec::*;
use crate::layers::*;
use crate::support::*;
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use sqlx::{PgConnection, query, query_scalar};
use std::time::Instant;
use unidock_model::*;
use unidock_pg::{Cut, connect};

pub(crate) async fn measure(
    socket: &std::path::Path,
    db: &mut PgConnection,
    source: &str,
    records: &[Vec<u8>],
    mode: &str,
) -> Result<()> {
    query(
        "CREATE TABLE bench.payload(n integer PRIMARY KEY,body bytea NOT NULL, h bytea NOT NULL)",
    )
    .execute(&mut *db)
    .await?;
    query("ALTER TABLE bench.payload ALTER COLUMN body SET STORAGE EXTERNAL")
        .execute(&mut *db)
        .await?;
    let lsn: String = query_scalar("SELECT pg_current_wal_insert_lsn()::text")
        .fetch_one(&mut *db)
        .await?;
    let cpu = usage()?.1;
    let start = Instant::now();
    let mut starts = vec![];
    let chunks = frames(records, mode, &mut starts)?;
    let mut tx = sqlx::Connection::begin(&mut *db).await?;
    for (i, batch) in chunks.chunks(512).enumerate() {
        query("INSERT INTO bench.payload SELECT $1::integer+ord-1,b,sha256(b) FROM unnest($2::bytea[]) WITH ORDINALITY AS u(b,ord)")
            .bind((i*512) as i32).bind(batch).execute(&mut *tx).await?;
    }
    tx.commit().await?;
    let write = start.elapsed().as_millis();
    let sizes:Value=query_scalar("SELECT jsonb_build_object('total',pg_total_relation_size(oid),'indexes',pg_indexes_size(oid),
        'toast',pg_total_relation_size(reltoastrelid),'wal',pg_wal_lsn_diff(pg_current_wal_insert_lsn(),$1::text::pg_lsn)) FROM pg_class WHERE oid='bench.payload'::regclass")
        .bind(lsn).fetch_one(&mut *db).await?;
    let mut latency = [vec![], vec![]];
    let mut raw = 0;
    for i in 0..40 {
        let record = (i * 7919 + 3) % records.len();
        let n = if mode.starts_with("IRF") {
            0
        } else if mode == "rows" {
            record
        } else {
            starts.partition_point(|&x| x <= record) - 1
        } as i32;
        query("SELECT pg_buffercache_evict_relation(id) FROM (SELECT unnest(ARRAY[oid,reltoastrelid,'bench.payload_pkey'::regclass::oid]) id FROM pg_class WHERE oid='bench.payload'::regclass) x")
            .execute(&mut *db).await?;
        for times in &mut latency {
            let t = Instant::now();
            let (body, h): (Vec<u8>, Vec<u8>) =
                sqlx::query_as("SELECT body,h FROM bench.payload WHERE n=$1")
                    .bind(n)
                    .fetch_one(&mut *db)
                    .await?;
            ensure!(sha(&body) == h, "digest");
            let decoded = decode(mode, &body, record)?;
            let value: Value = if source == "png" {
                Value::Null
            } else {
                serde_json::from_slice(&decoded)?
            };
            times.push(t.elapsed().as_micros());
            raw += decoded.len();
            if mode.starts_with("IRF") {
                let part = if mode == "IRF2" {
                    &value[(record / 64) % 4]
                } else {
                    &value
                };
                ensure!(
                    serde_json::to_vec(&part[record % 64])? == records[record],
                    "address"
                );
            } else if mode != "rows" {
                ensure!(
                    serde_json::to_vec(&value[record - starts[n as usize]])? == records[record],
                    "address"
                );
            } else {
                ensure!(decoded == records[record], "row")
            }
        }
    }
    // Lose an in-flight write by terminating its backend. Preserve the prior snapshot.
    let mut other = connect(socket, "fs", "postgres").await?;
    let pid: i32 = query_scalar("SELECT pg_backend_pid()")
        .fetch_one(&mut other)
        .await?;
    sqlx::raw_sql("BEGIN; UPDATE bench.payload SET body='lost' WHERE n=0")
        .execute(&mut other)
        .await?;
    let killed: bool = query_scalar("SELECT pg_terminate_backend($1,5000)")
        .bind(pid)
        .fetch_one(&mut *db)
        .await?;
    ensure!(killed, "kill");
    let t = Instant::now();
    query("CREATE TABLE bench.next (LIKE bench.payload INCLUDING ALL)")
        .execute(&mut *db)
        .await?;
    let copied = query("INSERT INTO bench.next SELECT * FROM bench.payload WHERE h=sha256(body)")
        .execute(&mut *db)
        .await?;
    ensure!(
        copied.rows_affected() == chunks.len() as u64,
        "copy after loss"
    );
    let copy = t.elapsed().as_micros();
    let mut modified = records.to_vec();
    if source == "png" {
        modified[0] = records
            .iter()
            .find(|r| **r != records[0])
            .context("distinct tile")?
            .clone();
    } else {
        let mut changed: Value = serde_json::from_slice(&records[0])?;
        changed["row"] = json!(0);
        modified[0] = serde_json::to_vec(&changed)?;
    }
    let next = frames(&modified, mode, &mut vec![])?;
    ensure!(
        chunks[0] != next[0] && chunks[1..] == next[1..],
        "change one part"
    );
    query("UPDATE bench.next SET body=$1,h=sha256($1) WHERE n=0")
        .bind(&next[0])
        .execute(&mut *db)
        .await?;
    let corrupt = if next.len() == 1 { 0i32 } else { 1 };
    let mut bad = next[corrupt as usize].clone();
    if mode.starts_with("IRF") {
        let int = |i| u32::from_be_bytes(bad[i..i + 4].try_into().unwrap()) as usize;
        let pos = 40 + int(4) + int(120);
        ensure!(decode(mode, &bad[..pos], 256).is_err(), "truncated frame");
        bad[pos] ^= 1;
        ensure!(
            decode(mode, &bad, if mode == "IRF1" { 64 } else { 256 }).is_err(),
            "neighbor digest"
        );
        ensure!(decode(mode, &bad, 0).is_ok(), "changed part");
    } else {
        bad[0] ^= 1;
    }
    query("UPDATE bench.next SET body=$1 WHERE n=$2")
        .bind(bad)
        .bind(corrupt)
        .execute(&mut *db)
        .await?;
    let detected: bool =
        query_scalar("SELECT count(*) FILTER(WHERE h<>sha256(body))=1 FROM bench.next")
            .fetch_one(&mut *db)
            .await?;
    ensure!(detected, "missed corruption");
    let t = Instant::now();
    query("UPDATE bench.next SET body=$1 WHERE n=$2 AND sha256($1)=h")
        .bind(&next[corrupt as usize])
        .bind(corrupt)
        .execute(&mut *db)
        .await?;
    let ok: bool = query_scalar("SELECT bool_and(h=sha256(body)) FROM bench.next")
        .fetch_one(&mut *db)
        .await?;
    ensure!(ok, "repair");
    let repair = t.elapsed().as_micros();
    for times in &mut latency {
        times.sort()
    }
    let (rss, ticks) = usage()?;
    println!(
        "E04 {source} {mode} N={} frames={} packed={} {sizes} write_ms={write} CPU_ticks={} HWM_KiB={rss} decoded_avg={} cold_us={}/{} warm_us={}/{} copy_us={copy} repair_us={repair}",
        records.len(),
        chunks.len(),
        chunks.iter().map(Vec::len).sum::<usize>(),
        ticks - cpu,
        raw / 80,
        latency[0][19],
        latency[0][37],
        latency[1][19],
        latency[1][37]
    );
    query("DROP TABLE bench.next,bench.payload")
        .execute(db)
        .await?;
    Ok(())
}

pub(crate) async fn run_storage() -> Result<()> {
    // Separate process per workload so VmHWM cannot inherit earlier allocations.
    use std::{
        env,
        io::{BufRead, Write as _},
        process::{Command, Stdio},
    };
    if let Ok(case) = env::var("FS_E04_CASE") {
        let (source, mode) = case.split_once('/').context("case")?;
        let socket = std::path::PathBuf::from(env::var("FS_SOCKET")?);
        let mut db = connect(&socket, "fs", "postgres").await?;
        sqlx::raw_sql("SET search_path=pg_catalog,public; SET statement_timeout=60000")
            .execute(&mut db)
            .await?;
        let docs = std::io::stdin()
            .lock()
            .split(b'\n')
            .collect::<std::io::Result<Vec<_>>>()?;
        let docs = if source == "png" {
            docs.into_iter()
                .map(hex::decode)
                .collect::<Result<Vec<_>, _>>()?
        } else {
            docs
        };
        let expected = match source {
            "pdf" => 32000,
            "xlsx" => 120000,
            "ocr" => 20110,
            "png" => 3426,
            _ => anyhow::bail!("unknown layer"),
        };
        ensure!(docs.len() == expected, "observations");
        measure(&socket, &mut db, source, &docs, mode).await?;
        if source == "png" {
            objects(&socket, &mut db, &docs).await?;
        }
        return Ok(());
    }
    let mut l = Lab::new(true).await?;
    let mut db = connect(&l.socket, &l.fs, "postgres").await?;
    sqlx::raw_sql("CREATE SCHEMA bench; CREATE EXTENSION pg_buffercache WITH SCHEMA public; SET search_path=pg_catalog,public; SET statement_timeout=60000").execute(&mut db).await?;
    let mut rows = String::from("<sheetData>");
    use std::fmt::Write;
    for r in 1..=120000 {
        write!(rows, r#"<row r="{r}"><c r="A{r}"><v>{r}</v></c></row>"#)?;
    }
    rows.push_str("</sheetData>");
    let input = synthetic(&rows)?;
    let c = synthetic_command(&input);
    let response = l
        .exchange(packet(&c, false), Some(input), Cut::None, false)
        .await?;
    let r: Accepted = serde_json::from_value(response["data"].clone())?;
    let t = Instant::now();
    unidock_cli::Runtime {
        db: &mut l.db,
        worker: &l.worker,
        files: &l.files,
        policy: &l.gate,
    }
    .build(&c, &r, false)
    .await?;
    println!("E04 input={} build_ms={}", c.bytes, t.elapsed().as_millis());
    let mut raw = vec![];
    let n = l.count("SELECT count(*) FROM lib_block").await?;
    for id in 0..n {
        let (codec, bytes, raw_size, raw_sha, packed_sha): (
            String,
            Vec<u8>,
            i32,
            Vec<u8>,
            Vec<u8>,
        ) = sqlx::query_as(
            "SELECT codec, body, raw_size, raw_sha, packed_sha FROM lib_block WHERE n=$1",
        )
        .bind(id as i32)
        .fetch_one(&mut l.db)
        .await?;
        let raw_bytes =
            unidock_pg::blocks::decode_block(&codec, &bytes, raw_size, &raw_sha, &packed_sha)?;
        let data: Value = serde_json::from_slice(&raw_bytes)?;
        for row in records(&data) {
            raw.push(serde_json::to_vec(row)?)
        }
    }
    ensure!(raw.len() == 120000, "coverage");
    let pages = pdf_records()?;
    let mut layers = vec![("xlsx", raw), ("pdf", pages)];
    if let Some(dir) = env::var_os("FS_E05_ROOT") {
        let (words, tiles) = e05_layers(std::path::Path::new(&dir))?;
        layers.extend([("ocr", words), ("png", tiles)]);
    }
    for (source, docs) in layers {
        let modes: &[&str] = match source {
            "png" => &["rows"],
            "ocr" => &["j64", "j256", "z64", "z256"],
            _ => &["rows", "j64", "j256", "z64", "z256", "IRF1", "IRF2"],
        };
        println!(
            "input {source} transport_bytes={} sha={}",
            docs.iter().map(Vec::len).sum::<usize>(),
            hash(docs.iter().flat_map(sha).collect::<Vec<_>>())
        );
        for mode in modes {
            let mut child = Command::new(env::current_exe()?)
                .args(["--ignored", "--nocapture", "--exact", "storage"])
                .env("FS_E04_CASE", format!("{source}/{mode}"))
                .stdin(Stdio::piped())
                .spawn()?;
            {
                let mut stream = std::io::BufWriter::new(child.stdin.take().context("stdin")?);
                for record in &docs {
                    stream.write_all(record)?;
                    stream.write_all(b"\n")?;
                }
                stream.flush()?;
            }
            ensure!(child.wait()?.success(), "case failed");
        }
    }
    Ok(())
}
