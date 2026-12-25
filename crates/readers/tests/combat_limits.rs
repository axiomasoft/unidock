//! Combat D17 limits verification: E01 disk-backed SST arena (>16 MiB) and 500-page PDF scan.
use anyhow::Result;
use std::fs::OpenOptions;
use std::path::PathBuf;
use unidock_readers::SstArena;

fn scratch_file(name: &str) -> PathBuf {
    let base = std::env::var("TMPDIR")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from(env!("CARGO_TARGET_TMPDIR")));
    base.join(format!("fs-combat-{}-{name}.bin", std::process::id()))
}

#[test]
fn e01_disk_sst_arena_over_16mib() -> Result<()> {
    let path = scratch_file("sst");
    let _ = std::fs::remove_file(&path);
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create_new(true)
        .open(&path)?;

    let mut arena = SstArena::from_file(file, 32 << 20);
    assert!(arena.is_disk_backed());

    // Generate >16 MiB of unique UTF-8 strings (120,000 rows x ~150 bytes ≈ 18 MiB).
    let count = 120_000usize;
    let pad = "Строительно-монтажная позиция ФСНБ-2022 №";
    for i in 0..count {
        let s = format!("{pad}{i:07} — бетонирование монолитных конструкций марки B25 W6 F150");
        let idx = arena.push(&s)?;
        assert_eq!(idx, i);
    }

    let stored = arena.stored_bytes();
    assert!(
        stored > 16 << 20,
        "expected >16 MiB SST arena, got {stored}"
    );
    assert_eq!(arena.len(), count);
    // RAM index holds only (u64, u32) per string — far smaller than the disk payload.
    assert!(arena.ram_index_bytes() < (stored as usize) / 4);

    for check in [0usize, 1, 59_999, count - 1] {
        let expected =
            format!("{pad}{check:07} — бетонирование монолитных конструкций марки B25 W6 F150");
        assert_eq!(arena.get(check)?, expected);
    }

    drop(arena);
    let _ = std::fs::remove_file(&path);
    Ok(())
}

#[cfg(feature = "pdf")]
fn build_minimal_pdf(pages: usize) -> Vec<u8> {
    let mut out = Vec::with_capacity(pages * 180 + 512);
    out.extend_from_slice(b"%PDF-1.4\n");
    // 1 = Catalog, 2 = Pages, 3..3+pages-1 = Page objects, 3+pages = single shared content stream
    let content_id = 3 + pages;
    let total_objs = content_id;
    let mut offsets = vec![0usize; total_objs + 1];

    let push_obj = |buf: &mut Vec<u8>, offsets: &mut [usize], id: usize, body: &str| {
        offsets[id] = buf.len();
        buf.extend_from_slice(format!("{id} 0 obj\n{body}\nendobj\n").as_bytes());
    };

    push_obj(
        &mut out,
        &mut offsets,
        1,
        "<< /Type /Catalog /Pages 2 0 R >>",
    );
    let kids: String = (0..pages)
        .map(|i| format!("{} 0 R", 3 + i))
        .collect::<Vec<_>>()
        .join(" ");
    push_obj(
        &mut out,
        &mut offsets,
        2,
        &format!("<< /Type /Pages /Count {pages} /Kids [ {kids} ] >>"),
    );
    for i in 0..pages {
        push_obj(
            &mut out,
            &mut offsets,
            3 + i,
            &format!(
                "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents {content_id} 0 R >>"
            ),
        );
    }
    let stream_body = b"q Q";
    push_obj(
        &mut out,
        &mut offsets,
        content_id,
        &format!(
            "<< /Length {} >>\nstream\n{}\nendstream",
            stream_body.len(),
            std::str::from_utf8(stream_body).unwrap()
        ),
    );

    let xref_pos = out.len();
    out.extend_from_slice(format!("xref\n0 {}\n", total_objs + 1).as_bytes());
    out.extend_from_slice(b"0000000000 65535 f \n");
    for offset in offsets.iter().skip(1) {
        out.extend_from_slice(format!("{offset:010} 00000 n \n").as_bytes());
    }
    out.extend_from_slice(
        format!(
            "trailer\n<< /Size {} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n",
            total_objs + 1
        )
        .as_bytes(),
    );
    out
}

#[cfg(feature = "pdf")]
#[test]
fn pdf_500_pages_structural_scan() -> Result<()> {
    use unidock_reader_api::Reader;
    use unidock_readers::Office;

    let pdf_bytes = build_minimal_pdf(500);
    let mut scratch = vec![0u8; 1 << 20];
    let reader = Office(std::cell::RefCell::new(&mut scratch));
    let catalog = reader.probe(&pdf_bytes)?;
    assert_eq!(catalog["format"], "pdf");
    let sheets = catalog["sheets"].as_array().expect("pdf pages array");
    assert_eq!(sheets.len(), 500);
    Ok(())
}
