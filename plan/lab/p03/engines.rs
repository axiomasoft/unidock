use calamine::{Reader, Xlsx, open_workbook};
use std::fs::read;
fn main() -> Result<(), Box<dyn std::error::Error>> {
    for (name, col) in [
        ("MIX-XLSX-001", 5),
        ("RATE-XLSX-001", 4),
        ("SPEC-XLSX-002", 3),
    ] {
        let mut book: Xlsx<_> = open_workbook(format!("{name}.xlsx"))?;
        let sheet = &book.sheet_names()[0];
        let f = book.worksheet_formula(sheet)?;
        let r = book.worksheet_range(sheet)?;
        println!(
            "{name}: {:?} -> {:?}",
            f.get_value((2, col)),
            r.get_value((2, col))
        );
    }
    let raw = read("rows")?;
    let full = zstd::bulk::compress(&raw, 3)?;
    for size in [65536, 262144, 1048576] {
        let mut stored = 0;
        let mut frames = 0;
        for chunk in raw.chunks(size) {
            let frame = zstd::bulk::compress(chunk, 3)?;
            assert_eq!(zstd::bulk::decompress(&frame, size)?, chunk);
            assert!(zstd::bulk::decompress(&frame, chunk.len() - 1).is_err());
            stored += frame.len();
            frames += 1;
        }
        println!(
            "raw={} one={} bound={size} frames={frames} stored={stored}",
            raw.len(),
            full.len()
        );
    }
    Ok(())
}
