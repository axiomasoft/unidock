//! E04. Run only on a fresh tests/cluster.sh cluster, never on a service database.
mod support;
use anyhow::{Context, Result, ensure};
use fasynthes_model::*;
use fasynthes_pg::{Cut, connect};
use serde_json::{Value, json};
use sqlx::{PgConnection, query, query_scalar};
use std::time::Instant;
use support::*;

fn array(records: &[Vec<u8>]) -> Vec<u8> {
    let mut raw = vec![b'['];
    for (i, s) in records.iter().enumerate() {
        if i > 0 {
            raw.push(b',')
        }
        raw.extend(s);
    }
    raw.push(b']');
    raw
}
fn frames(records: &[Vec<u8>], mode: &str, starts: &mut Vec<usize>) -> Result<Vec<Vec<u8>>> {
    let mut chunks = vec![];
    if mode == "rows" {
        return Ok(records.to_vec());
    }
    if mode.starts_with("IRF") {
        // IRF1 uses one logical part per frame. IRF2 groups four parts.
        let mut dir = vec![];
        let mut body = vec![];
        let grouped = mode == "IRF2";
        let parts: Vec<_> = records.chunks(64).map(array).collect();
        let data = parts
            .chunks(if grouped { 4 } else { 1 })
            .map(|s| if grouped { array(s) } else { s[0].clone() });
        for raw in std::iter::once(b"{}".to_vec()).chain(data) {
            let frame = zstd::bulk::compress(&raw, 3)?;
            dir.extend((body.len() as u32).to_be_bytes());
            dir.extend((frame.len() as u32).to_be_bytes());
            dir.extend(sha(&frame));
            body.extend(frame);
        }
        let mut all = mode.as_bytes().to_vec();
        all.extend((dir.len() as u32).to_be_bytes());
        all.extend(if grouped {
            sha([&all[..], &dir].concat())
        } else {
            sha(&dir)
        });
        all.extend(dir);
        all.extend(body);
        return Ok(vec![all]);
    }
    let pack = |rows: &[Vec<u8>]| -> Result<Vec<u8>> {
        let bytes = array(rows);
        if mode.starts_with('j') {
            Ok(bytes)
        } else {
            Ok(zstd::bulk::compress(&bytes, 3)?)
        }
    };
    let limit = if mode.ends_with("64") { 65536 } else { 262144 };
    let (mut base, mut size) = (0, 2);
    for (i, rec) in records.iter().enumerate() {
        if size + rec.len() + 1 > limit {
            ensure!(i > base, "record too large");
            starts.push(base);
            chunks.push(pack(&records[base..i])?);
            base = i;
            size = 2;
        }
        size += rec.len() + 1;
    }
    starts.push(base);
    chunks.push(pack(&records[base..])?);
    Ok(chunks)
}
fn decode(mode: &str, buf: &[u8], index: usize) -> Result<Vec<u8>> {
    if mode == "rows" || mode.starts_with('j') {
        return Ok(buf.to_vec());
    }
    let mut input = buf;
    if mode.starts_with("IRF") {
        let int = |p| -> Result<usize> {
            Ok(u32::from_be_bytes(buf.get(p..p + 4).context("bounds")?.try_into()?) as usize)
        };
        let end = 40 + int(4)?;
        let dir = buf.get(40..end).context("directory")?;
        ensure!(
            buf.starts_with(mode.as_bytes())
                && dir.len().is_multiple_of(40)
                && dir.len() <= 4000000,
            "header"
        );
        let grouped = mode == "IRF2";
        ensure!(
            buf[8..40]
                == if grouped {
                    sha([&buf[..8], dir].concat())
                } else {
                    sha(dir)
                },
            "directory"
        );
        let n = 1 + index / if grouped { 256 } else { 64 };
        let off = 40 + n * 40;
        ensure!(off + 40 <= end, "entry");
        let start = end + int(off)?;
        input = buf.get(start..start + int(off + 4)?).context("frame")?;
        ensure!(sha(input) == buf[off + 8..off + 40], "frame digest");
    }
    Ok(zstd::bulk::decompress(input, 1048576)?)
}
fn usage() -> Result<(u64, u64)> {
    let s = std::fs::read_to_string("/proc/self/status")?;
    let rss = s
        .lines()
        .find(|x| x.starts_with("VmHWM:"))
        .context("rss")?
        .split_whitespace()
        .nth(1)
        .context("units")?
        .parse()?;
    let stat = std::fs::read_to_string("/proc/self/stat")?;
    let fields: Vec<_> = stat.split_whitespace().collect();
    Ok((rss, fields[13].parse::<u64>()? + fields[14].parse::<u64>()?))
}

async fn measure(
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
#[tokio::test]
#[ignore = "fresh cluster, release only"]
async fn storage() -> Result<()> {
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
    fasynthes_fasynthes::Runtime {
        db: &mut l.db,
        worker: &l.worker,
        files: &l.files,
        policy: &l.gate,
    }
    .build(&c, &r, false)
    .await?;
    println!("E04 input={} build_ms={}", c.bytes, t.elapsed().as_millis());
    let mut raw = vec![];
    let n = l.count("SELECT count(*) FROM block").await?;
    for id in 0..n {
        let bytes: Vec<u8> = query_scalar("SELECT body FROM block WHERE n=$1")
            .bind(id as i32)
            .fetch_one(&mut l.db)
            .await?;
        let data: Value = serde_json::from_slice(&bytes)?;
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

// Known observations for storage only. The product PDF reader belongs to stage 05.
fn pdf_records() -> Result<Vec<Vec<u8>>> {
    use std::fmt::Write;
    let mut pdf = String::from("%PDF-1.4\n");
    let mut offsets = vec![];
    let mut records = vec![];
    let kids = (0..500)
        .map(|p| format!("{} 0 R ", 4 + 2 * p))
        .collect::<String>();
    for obj in [
        "<< /Type /Catalog /Pages 2 0 R >>".to_string(),
        format!("<< /Type /Pages /Count 500 /Kids [{kids}] >>"),
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>".to_string(),
    ] {
        offsets.push(pdf.len());
        writeln!(pdf, "{} 0 obj\n{obj}\nendobj", offsets.len())?;
    }
    for p in 1..=500 {
        let id = 2 * p + 2;
        offsets.push(pdf.len());
        writeln!(
            pdf,
            "{id} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> /Contents {} 0 R >>\nendobj",
            id + 1
        )?;
        let mut content = String::from("BT /F1 8 Tf 36 770 Td 11 TL\n");
        let mut lines = vec![];
        for line in 1..=64 {
            let text = format!(
                "Page {p} line {line} native text in reference stream. Value {}.",
                p * line
            );
            lines.push((content.len() + 1, text.clone()));
            writeln!(content, "({text}) Tj T*")?;
        }
        content.push_str("ET\n");
        offsets.push(pdf.len());
        writeln!(
            pdf,
            "{} 0 obj\n<< /Length {} >>\nstream",
            id + 1,
            content.len()
        )?;
        let base = pdf.len();
        write!(pdf, "{content}endstream\nendobj\n")?;
        for (i, (offset, text)) in lines.iter().enumerate() {
            let start = base + offset;
            let end = start + text.len();
            ensure!(&pdf[start..end] == text, "source");
            records.push(serde_json::to_vec(&json!({"page":p,"row":i+1,"object":id+1,"generation":0,"layer":"native","range":[start,end],"text":text}))?);
        }
    }
    let xref = pdf.len();
    let count = offsets.len() + 1;
    writeln!(pdf, "xref\n0 {count}\n0000000000 65535 f ")?;
    for pos in offsets {
        writeln!(pdf, "{pos:010} 00000 n ")?;
    }
    writeln!(
        pdf,
        "trailer\n<< /Size {count} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF"
    )?;
    println!("E04 pdf={} sha={}", pdf.len(), hash(pdf.as_bytes()));
    std::fs::write(
        std::path::PathBuf::from(std::env::var("CARGO_TARGET_DIR")?).join("e04.pdf"),
        pdf,
    )?;
    Ok(records)
}

// Use the completed private trial, never send paths or observations to stdout.
type Records = Vec<Vec<u8>>;

fn e05_layers(root: &std::path::Path) -> Result<(Records, Records)> {
    let mut paths = vec![];
    for folder in std::fs::read_dir(root)? {
        let folder = folder?;
        if folder.file_type()?.is_dir() {
            for entry in std::fs::read_dir(folder.path())? {
                let entry = entry?;
                if entry.file_type()?.is_file() {
                    paths.push(entry.path());
                }
            }
        }
    }
    paths.sort();
    let mut words = vec![];
    let mut tiles = vec![];
    let mut pages = 0;
    for path in paths {
        if path.extension().is_some_and(|s| s == "png") {
            let png = std::fs::read(path)?;
            ensure!(png.starts_with(b"\x89PNG\r\n\x1a\n"), "tile");
            // Only the line-oriented test transport uses hex.
            tiles.push(hex::encode(png).into_bytes());
        } else if path.to_string_lossy().ends_with(".ocr.json") {
            let layer: Value = serde_json::from_slice(&std::fs::read(path)?)?;
            pages += 1;
            for engine in ["paddle", "tesseract"] {
                for (i, word) in layer[engine].as_array().context("OCR")?.iter().enumerate() {
                    words.push(serde_json::to_vec(
                        &json!({"page":pages,"engine":engine,"row":i+1,"word":word}),
                    )?);
                }
            }
        }
    }
    ensure!(pages == 35, "E05 coverage");
    Ok((words, tiles))
}

// Cost probe only. No object path or credential is given to a host.
// The temporary directory and table disappear with the lab.
async fn objects(socket: &std::path::Path, db: &mut PgConnection, tiles: &Records) -> Result<()> {
    use std::{fs::File, io::Write, os::unix::fs::MetadataExt};
    let root = tempfile::tempdir()?;
    let dir = File::open(root.path())?;
    let put = |tile: &[u8]| -> Result<Vec<u8>> {
        let h = sha(tile);
        let path = root.path().join(hex::encode(&h));
        match File::create_new(&path) {
            Ok(mut file) => {
                file.write_all(tile)?;
                file.sync_all()?;
            }
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {
                ensure!(std::fs::read(path)? == tile, "conflict");
            }
            Err(e) => return Err(e.into()),
        }
        Ok(h)
    };
    query("CREATE TABLE bench.links(n integer PRIMARY KEY,h bytea NOT NULL)")
        .execute(&mut *db)
        .await?;
    // The durable object survives a backend crash before the reference commits.
    let first = put(&tiles[0])?;
    dir.sync_all()?;
    let mut other = connect(socket, "fs", "postgres").await?;
    query("BEGIN").execute(&mut other).await?;
    let pid: i32 = query_scalar("INSERT INTO bench.links VALUES(0,$1) RETURNING pg_backend_pid()")
        .bind(&first)
        .fetch_one(&mut other)
        .await?;
    let killed: bool = query_scalar("SELECT pg_terminate_backend($1,5000)")
        .bind(pid)
        .fetch_one(&mut *db)
        .await?;
    let empty: bool = query_scalar("SELECT NOT EXISTS(SELECT FROM bench.links)")
        .fetch_one(&mut *db)
        .await?;
    ensure!(
        killed && empty && root.path().read_dir()?.count() == 1,
        "orphan"
    );
    let lsn: String = query_scalar("SELECT pg_current_wal_insert_lsn()::text")
        .fetch_one(&mut *db)
        .await?;
    let start = Instant::now();
    let hashes: Vec<_> = tiles.iter().map(|t| put(t)).collect::<Result<_>>()?;
    dir.sync_all()?;
    query("INSERT INTO bench.links SELECT ord-1,h FROM unnest($1::bytea[]) WITH ORDINALITY AS x(h,ord)")
        .bind(&hashes).execute(&mut *db).await?;
    let write = start.elapsed().as_millis();
    let sizes: Value = query_scalar(
        "SELECT jsonb_build_object('total',pg_total_relation_size('bench.links'),
        'wal',pg_wal_lsn_diff(pg_current_wal_insert_lsn(),$1::text::pg_lsn))",
    )
    .bind(lsn)
    .fetch_one(&mut *db)
    .await?;
    let refs: Vec<Vec<u8>> = query_scalar("SELECT h FROM bench.links ORDER BY n")
        .fetch_all(&mut *db)
        .await?;
    ensure!(refs == hashes, "links");
    let mut objects = 0;
    let mut bytes = 0;
    let mut allocated = dir.metadata()?.blocks() * 512;
    for entry in root.path().read_dir()? {
        let entry = entry?;
        let data = std::fs::read(entry.path())?;
        ensure!(
            entry.file_name().to_str() == Some(&hash(&data)),
            "object integrity"
        );
        objects += 1;
        bytes += data.len();
        allocated += entry.metadata()?.blocks() * 512;
    }
    ensure!(
        objects == refs.iter().collect::<std::collections::HashSet<_>>().len(),
        "missing"
    );
    let mut times = vec![];
    for i in 0..40 {
        let n = (i * 7919 + 3) % tiles.len();
        let start = Instant::now();
        let h: Vec<u8> = query_scalar("SELECT h FROM bench.links WHERE n=$1")
            .bind(n as i32)
            .fetch_one(&mut *db)
            .await?;
        let data = std::fs::read(root.path().join(hex::encode(&h)))?;
        ensure!(sha(&data) == h && data == tiles[n], "wrong tile");
        times.push(start.elapsed().as_micros());
    }
    times.sort();
    println!(
        "objects png N={} unique={objects} bytes={bytes} allocated={allocated} links={sizes} write_ms={write} warm_us={}/{} orphan_reused=1",
        tiles.len(),
        times[19],
        times[37]
    );
    Ok(())
}
