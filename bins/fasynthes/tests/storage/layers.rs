use anyhow::{Context, Result, ensure};
use fasynthes_model::*;
use fasynthes_pg::connect;
use serde_json::{Value, json};
use sqlx::{PgConnection, query, query_scalar};
use std::time::Instant;

pub(crate) fn pdf_records() -> Result<Vec<Vec<u8>>> {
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
pub(crate) type Records = Vec<Vec<u8>>;

pub(crate) fn e05_layers(root: &std::path::Path) -> Result<(Records, Records)> {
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
pub(crate) async fn objects(
    socket: &std::path::Path,
    db: &mut PgConnection,
    tiles: &Records,
) -> Result<()> {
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
