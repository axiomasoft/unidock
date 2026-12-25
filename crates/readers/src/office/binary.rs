use super::*;
use calamine::{Data, Reader, SheetVisible, Xls};
use std::io::{Cursor, Read};
use unidock_model::Error;
use unidock_model::{EXPANDED, column};

fn u16_at(data: &[u8], i: usize) -> Result<u16> {
    Ok(u16::from_le_bytes(
        data.get(i..i + 2).context("bounds")?.try_into()?,
    ))
}
fn number(data: &[u8], i: usize) -> Result<usize> {
    Ok(u32::from_le_bytes(data.get(i..i + 4).context("bounds")?.try_into()?) as usize)
}
fn stream(file: &mut cfb::CompoundFile<Cursor<&[u8]>>, path: &str) -> Result<Vec<u8>> {
    let mut bytes = vec![];
    file.open_stream(path)?
        .take(EXPANDED + 1)
        .read_to_end(&mut bytes)?;
    ensure!(bytes.len() as u64 <= EXPANDED, Error::Limit);
    Ok(bytes)
}
pub(super) fn compound(input: &[u8], emit: Option<&mut Emit>) -> Result<Value> {
    let marker: Vec<_> = "EncryptedPackage"
        .encode_utf16()
        .flat_map(u16::to_le_bytes)
        .collect();
    if input.windows(marker.len()).any(|x| x == marker) {
        bail!(Error::Encrypted)
    }
    let mut file = cfb::CompoundFile::open(Cursor::new(input))?;
    let inventory: Vec<_> = file
        .walk()
        .filter(|e| e.is_stream())
        .map(|e| json!({"path":e.path().to_string_lossy(),"bytes":e.len()}))
        .collect();
    ensure!(inventory.len() <= 256, Error::Limit);
    let book = ["Workbook", "Book"].into_iter().find(|p| file.is_stream(p));
    if file.is_stream("WordDocument") {
        ensure!(book.is_none(), Error::Ambiguous);
        let doc = stream(&mut file, "WordDocument")?;
        ensure!(u16_at(&doc, 0)? == 0xa5ec, "doc");
        let flags = u16_at(&doc, 10)?;
        ensure!(flags & 0x8100 == 0, Error::Encrypted);
        let table = stream(
            &mut file,
            if flags & 0x200 != 0 {
                "1Table"
            } else {
                "0Table"
            },
        )?;
        let mut parts = vec![pieces(&doc, &table)?];
        for e in &inventory {
            let path = e["path"].as_str().context("stream")?;
            if path.starts_with("/ObjectPool/") {
                let mut attachment = TextPart::new(path);
                attachment.gap = Some("embedded_layer");
                parts.push(attachment);
            }
        }
        return text("doc", json!(inventory), parts, emit);
    }
    let path = book.context(Error::Unsupported)?;
    let raw = stream(&mut file, path)?;
    biff::read(input, &raw, path, inventory, emit)
}

mod biff;

// MS-DOC FibRgFcLcb97, CLX, PlcPcd. Keep physical offsets distinct from character positions.
fn pieces(doc: &[u8], table: &[u8]) -> Result<TextPart> {
    let fc = number(doc, 0x1a2)?;
    let len = number(doc, 0x1a6)?;
    let mut clx = table.get(fc..fc + len).context("clx")?;
    while clx.first() == Some(&1) {
        clx = clx.get(3 + u16_at(clx, 1)? as usize..).context("prc")?
    }
    ensure!(clx.first() == Some(&2), "pcdt");
    let n = number(clx, 1)?;
    ensure!(n >= 4 && (n - 4).is_multiple_of(12), "pcd");
    let plc = clx.get(5..5 + n).context("plc")?;
    let count = (n - 4) / 12;
    let mut part = TextPart::new("WordDocument");
    part.gap = Some("doc_formatting");
    let mut size = 0;
    for i in 0..count {
        let a = number(plc, i * 4)?;
        let b = number(plc, i * 4 + 4)?;
        ensure!(b >= a, "cp");
        let pos = number(plc, (count + 1) * 4 + i * 8 + 2)?;
        let compressed = pos & 0x40000000 != 0;
        let start = if compressed {
            (pos & 0x3fffffff) / 2
        } else {
            pos
        };
        let end = start + (b - a) * if compressed { 1 } else { 2 };
        size += end - start;
        ensure!(size <= EXPANDED as usize, Error::Limit);
        let data = doc.get(start..end).context("piece")?;
        let value = if compressed {
            encoding_rs::WINDOWS_1252
                .decode_without_bom_handling(data)
                .0
                .into_owned()
        } else {
            let pairs = data.as_chunks::<2>().0;
            let mut units = Vec::new();
            units
                .try_reserve_exact(pairs.len())
                .map_err(|_| anyhow::anyhow!(Error::Limit))?;
            units.extend(pairs.iter().map(|p| u16::from_le_bytes([p[0], p[1]])));
            String::from_utf16(&units)?
        };
        part.add(json!({"range":[start,end],"cp":[a,b],"encoding":if compressed{"FcCompressed"}else{"UTF-16LE"},"text":value}))?;
    }
    Ok(part)
}
