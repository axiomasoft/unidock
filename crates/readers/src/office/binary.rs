use super::*;
use calamine::{Data, Reader, SheetVisible, Xls};
use fasynthes_model::{EXPANDED, column};
use std::io::{Cursor, Read};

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
    ensure!(bytes.len() as u64 <= EXPANDED, "limit");
    Ok(bytes)
}
pub(super) fn compound(input: &[u8], emit: Option<&mut Emit>) -> Result<Value> {
    let marker: Vec<_> = "EncryptedPackage"
        .encode_utf16()
        .flat_map(u16::to_le_bytes)
        .collect();
    if input.windows(marker.len()).any(|x| x == marker) {
        bail!("encrypted")
    }
    let mut file = cfb::CompoundFile::open(Cursor::new(input))?;
    let inventory: Vec<_> = file
        .walk()
        .filter(|e| e.is_stream())
        .map(|e| json!({"path":e.path().to_string_lossy(),"bytes":e.len()}))
        .collect();
    ensure!(inventory.len() <= 256, "limit");
    let book = ["Workbook", "Book"].into_iter().find(|p| file.is_stream(p));
    if file.is_stream("WordDocument") {
        ensure!(book.is_none(), "ambiguous");
        let doc = stream(&mut file, "WordDocument")?;
        ensure!(u16_at(&doc, 0)? == 0xa5ec, "doc");
        let flags = u16_at(&doc, 10)?;
        ensure!(flags & 0x8100 == 0, "encrypted");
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
    let raw = stream(&mut file, book.context("unsupported")?)?;
    let mut offsets = vec![];
    let mut at = 0;
    while at + 4 <= raw.len() {
        let id = u16_at(&raw, at)?;
        let len = u16_at(&raw, at + 2)? as usize;
        if id == 0xa {
            break;
        }
        if id == 0x2f {
            bail!("encrypted")
        }
        if id == 0x85 {
            offsets.push(number(&raw, at + 4)?)
        }
        at += 4 + len;
    }
    let mut xls = Xls::new(Cursor::new(input))?;
    let mut parts = vec![];
    for (i, s) in xls.sheets_metadata().iter().enumerate() {
        let visibility = match s.visible {
            SheetVisible::Hidden => "hidden",
            SheetVisible::VeryHidden => "veryHidden",
            _ => "visible",
        };
        parts.push(json!({"part":format!("sheet{}",i+1),"format":"xls","grouped":true,"name":s.name,"visibility":visibility,"offset":offsets.get(i),"projection":"BIFF/calamine"}));
    }
    ensure!(
        !parts.is_empty() && parts.len() == offsets.len(),
        "ambiguous"
    );
    parts[0]["package"] = json!(inventory);
    deliver(
        json!({"format":"xls","inventory":inventory,"sheets":parts}),
        emit,
        |i, loc, out| {
            let name = loc["name"].as_str().context("sheet")?;
            let Ok(range) = xls.worksheet_range(name) else {
                return Ok(Some("unsupported_sheet"));
            };
            let formulas = xls.worksheet_formula(name).ok();
            let mut map = BTreeMap::new();
            let mut hidden = std::collections::BTreeSet::new();
            let mut cols = [false; 256];
            let mut pos = offsets[i];
            while pos + 4 <= raw.len() {
                let id = u16_at(&raw, pos)?;
                let end = pos + 4 + u16_at(&raw, pos + 2)? as usize;
                let data = raw.get(pos + 4..end).context("record")?;
                if id == 10 {
                    break;
                }
                match id {
                    0x208 if data.len() >= 16 && data[12] & 32 != 0 => {
                        hidden.insert(u16_at(data, 0)? as u32);
                    }
                    0x7d if data.len() >= 10 && data[8] & 1 != 0 => {
                        let a = u16_at(data, 0)? as usize;
                        let b = (u16_at(data, 2)? as usize).min(255);
                        if a <= b {
                            cols[a..=b].fill(true)
                        }
                    }
                    0x203 | 0x204 | 0xfd | 0x205 | 0x27e | 6 | 0xbd | 0x201 | 0xbe => {
                        let row = u16_at(data, 0)? as u32;
                        let col = u16_at(data, 2)? as u32;
                        let last = if matches!(id, 0xbd | 0xbe) {
                            u16_at(data, data.len() - 2)? as u32
                        } else {
                            col
                        };
                        ensure!(last < 256 && last >= col, "BIFF");
                        for x in col..=last {
                            ensure!(map.len() < 300000, "limit");
                            let xf = 4 + ((x - col) as usize) * if id == 0xbd { 6 } else { 2 };
                            map.insert((row, x), (pos, end, id, u16_at(data, xf)?));
                        }
                    }
                    _ => {}
                }
                pos = end;
            }
            let (r0, c0) = range.start().unwrap_or_default();
            for (r, values) in range.rows().enumerate() {
                let y = r0 + r as u32;
                let mut row = json!({"row":y+1,"hidden":hidden.contains(&y),"cells":{},"raw":{},"strings":{},"ranges":{}});
                for (x, v) in values.iter().enumerate() {
                    let x = c0 + x as u32;
                    let entry = map.get(&(y, x));
                    if v == &Data::Empty && entry.is_none() {
                        continue;
                    }
                    let addr = format!("{}{}", column(x + 1)?, y + 1);
                    let formula = formulas
                        .as_ref()
                        .and_then(|f| f.get_value((y, x)))
                        .filter(|f| !f.is_empty())
                        .map(|f| json!({"source":f,"attributes":{"projection":"BIFF"}}));
                    let kind = match v {
                        Data::Bool(_) => "b",
                        Data::Error(_) => "e",
                        Data::String(_) => "str",
                        Data::DateTime(_) | Data::DateTimeIso(_) => "d",
                        _ => "n",
                    };
                    let value = v.to_string();
                    let cache = if value.is_empty() {
                        json!({"state":if kind=="str"{"empty_string"}else{"absent"}})
                    } else {
                        json!({"state":if kind=="e"{"error"}else{"present"},"lexeme":value})
                    };
                    row["cells"][&addr] = json!({"v":1,"cell":addr,"type":kind,"style":entry.map(|e|e.3),"formula":formula,"cache":cache,"raw_ref":addr,"visibility":{"sheet":loc["visibility"],"row":hidden.contains(&y),"col":cols.get(x as usize).copied().unwrap_or(false)},"master_cell":null,"master_anchor":null,"sst_index":null,"merge_origin":null});
                    row["ranges"][&addr] = json!(entry);
                    row["raw"][&addr] = json!(
                        entry
                            .map(|(a, b, _, _)| hex::encode(&raw[*a..*b]))
                            .unwrap_or_default()
                    );
                }
                out.push(row)?;
            }
            Ok(Some("biff_projection"))
        },
    )
}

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
        ensure!(size <= EXPANDED as usize, "limit");
        let data = doc.get(start..end).context("piece")?;
        let value = if compressed {
            encoding_rs::WINDOWS_1252
                .decode_without_bom_handling(data)
                .0
                .into_owned()
        } else {
            String::from_utf16(
                &data
                    .as_chunks::<2>()
                    .0
                    .iter()
                    .map(|p| u16::from_le_bytes([p[0], p[1]]))
                    .collect::<Vec<_>>(),
            )?
        };
        part.add(json!({"range":[start,end],"cp":[a,b],"encoding":if compressed{"FcCompressed"}else{"UTF-16LE"},"text":value}))?;
    }
    Ok(part)
}
