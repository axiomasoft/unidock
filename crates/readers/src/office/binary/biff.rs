//! BIFF record addresses are half-open offsets in the OLE stream, not the CFB file.
use super::*;
use std::collections::BTreeSet;
use unidock_model::Error;

struct Record<'a> {
    id: u16,
    body: &'a [u8],
    end: usize,
}

fn record(raw: &[u8], start: usize) -> Result<Record<'_>> {
    let end = start + 4 + u16_at(raw, start + 2)? as usize;
    Ok(Record {
        id: u16_at(raw, start)?,
        body: raw.get(start + 4..end).context("record")?,
        end,
    })
}

#[derive(Default)]
struct Styles {
    xf: Vec<String>,
    format_ids: Vec<u16>,
    formats: Vec<String>,
    zero_masks: BTreeMap<u16, usize>,
}

impl Styles {
    fn format(&mut self, data: &[u8]) -> Result<()> {
        self.formats.push(hex::encode(data));
        let id = u16_at(data, 0)?;
        let n = u16_at(data, 2)? as usize;
        let mask = data.get(5..).context("FORMAT")?;
        if (1..=64).contains(&n)
            && match data[4] {
                0 => mask == vec![b'0'; n],
                1 => mask == [b'0', 0].repeat(n),
                _ => false,
            }
        {
            self.zero_masks.insert(id, n);
        }
        Ok(())
    }
}

type Span = [u32; 4]; // first and last row, first and last column
fn spans(raw: &[u8], mut at: usize) -> Result<Vec<Span>> {
    let mut spans = vec![];
    loop {
        let rec = record(raw, at)?;
        match rec.id {
            0xa => return Ok(spans),
            0xe5 => {
                let count = u16_at(rec.body, 0)? as usize;
                ensure!(
                    rec.body.len() == 2 + 8 * count && spans.len() + count <= 16384,
                    "merges"
                );
                for d in rec.body[2..].as_chunks::<8>().0 {
                    let [a, b, x, y] =
                        [0, 2, 4, 6].map(|i| u16::from_le_bytes([d[i], d[i + 1]]) as u32);
                    ensure!(a <= b && x <= y && y < 256, "merge bounds");
                    spans.push([a, b, x, y]);
                }
            }
            _ => {}
        }
        at = rec.end;
    }
}

pub(super) fn read(
    input: &[u8],
    raw: &[u8],
    path: &str,
    inventory: Vec<Value>,
    emit: Option<&mut Emit>,
) -> Result<Value> {
    let mut offsets = vec![];
    let mut styles = Styles::default();
    let mut date1904 = false;
    let mut at = 0;
    let first = record(raw, 0)?;
    let biff8 = first.id == 0x809 && u16_at(first.body, 0)? == 0x600;
    loop {
        let r = record(raw, at)?;
        match r.id {
            0xa => break,
            0x2f => bail!(Error::Encrypted),
            0x85 => offsets.push(number(r.body, 0)?),
            0x22 => date1904 = u16_at(r.body, 0)? == 1,
            0xe0 => {
                styles.format_ids.push(u16_at(r.body, 2)?);
                styles.xf.push(hex::encode(r.body));
            }
            0x41e if biff8 => styles.format(r.body)?,
            _ => {}
        }
        at = r.end;
    }
    let mut xls = Xls::new(Cursor::new(input))?;
    let metadata = xls.sheets_metadata();
    ensure!(
        !metadata.is_empty() && metadata.len() == offsets.len() && offsets.len() <= 1024,
        Error::Ambiguous
    );
    let mut parts = vec![];
    let mut merges = vec![];
    let mut seen = BTreeSet::new();
    for (i, s) in metadata.iter().enumerate() {
        let visibility = match s.visible {
            SheetVisible::Hidden => "hidden",
            SheetVisible::VeryHidden => "veryHidden",
            _ => "visible",
        };
        let offset = offsets[i];
        ensure!(seen.insert(offset), "duplicate sheet");
        let ranges = spans(raw, offset)?;
        parts.push(
            json!({"part":format!("sheet{}",i+1),"format":"xls","grouped":true,
            "name":s.name,"visibility":visibility,"offset":offset,"stream":path,"date1904":date1904,
            "merge_spans":ranges,"projection":"BIFF/2"}),
        );
        merges.push(ranges);
    }
    parts[0]["package"] = json!(inventory);
    parts[0]["xf"] = json!(styles.xf);
    parts[0]["formats"] = json!(styles.formats);
    deliver(
        json!({"format":"xls","inventory":inventory,"sheets":parts}),
        emit,
        |i, loc, out| {
            let sheet = Sheet::parse(raw, offsets[i], &merges[i])?;
            let mut transport_err = None;
            let res = (|| -> Result<Option<&'static str>> {
                let name = loc["name"].as_str().context("sheet")?;
                let Ok(range) = xls.worksheet_range(name) else {
                    return Ok(Some("unsupported_sheet"));
                };
                let formulas = xls.worksheet_formula(name).ok();
                let mut gap = if biff8 {
                    sheet.gap
                } else {
                    Some("biff_projection")
                };
                let mut rows = sheet.cells.into_iter().peekable();
                while let Some(&((y, _), _)) = rows.peek() {
                    let hidden = sheet.hidden.contains(&y);
                    let mut row = json!({"row":y+1,"hidden":hidden,"cells":{},"raw":{},"strings":{},"ranges":{},"display":{}});
                    while let Some(((_, x), (pos, xf))) = rows.next_if(|((r, _), _)| *r == y) {
                        let rec = record(raw, pos)?;
                        let addr = address(y, x)?;
                        let style = u16_at(rec.body, xf)?;
                        let fmt = styles.format_ids.get(style as usize).copied();
                        if fmt.is_none() {
                            gap.get_or_insert("invalid_style");
                        }
                        let projected = range.get_value((y, x));
                        let (kind, cache) = value(&rec, xf, fmt, projected)?;
                        let formula = if rec.id == 6 {
                            if matches!(gap, None | Some("biff_display")) {
                                gap = Some("biff_formula_projection");
                            }
                            let n = u16_at(rec.body, 20)? as usize;
                            let tokens = rec.body.get(22..22 + n).context("formula")?;
                            if biff8 && let Some(refs) = local_refs(tokens) {
                                row["local_refs"][&addr] = json!(refs);
                            }
                            let source = formulas
                                .as_ref()
                                .and_then(|f| f.get_value((y, x)))
                                .filter(|f| !f.starts_with("Unrecognised formula"))
                                .map(String::as_str)
                                .unwrap_or("");
                            Some(
                                json!({"source":source,"attributes":{"projection":"BIFF","tokens":hex::encode(tokens)}}),
                            )
                        } else {
                            None
                        };
                        if cache["state"] == "absent" && kind != "blank" {
                            gap = Some("biff_missing_value");
                        }
                        if rec.id == 6 && rec.body[6] == 0 && rec.body[12..14] == [255, 255] {
                            let next = record(raw, rec.end)?;
                            if next.id == 0x207 {
                                row["string_cache"][&addr] = json!({"range":[rec.end,next.end],"raw":hex::encode(&raw[rec.end..next.end])});
                            }
                        }
                        let sst = if rec.id == 0xfd {
                            Some(number(rec.body, 6)?)
                        } else {
                            None
                        };
                        let display = display_text(
                            kind,
                            &cache,
                            fmt.and_then(|id| styles.zero_masks.get(&id).copied()),
                        );
                        if display.is_none() && kind != "blank" {
                            gap.get_or_insert("biff_display");
                        }
                        row["display"][&addr] = json!(display);
                        let origin = sheet
                            .origins
                            .get(&(y, x))
                            .map(|&(r, c)| address(r, c))
                            .transpose()?;
                        row["cells"][&addr] = json!({"v":1,"cell":addr,"type":kind,"style":style,
                        "formula":formula,"cache":cache,"raw_ref":addr,
                        "visibility":{"sheet":loc["visibility"],"row":hidden,"col":sheet.cols[x as usize]},
                        "master_cell":null,"master_anchor":null,"sst_index":sst,"merge_origin":origin});
                        row["ranges"][&addr] = json!([pos, rec.end, rec.id, style]);
                        row["raw"][&addr] = json!(hex::encode(&raw[pos..rec.end]));
                    }
                    if let Err(e) = out.push(row) {
                        transport_err = Some(e);
                        bail!("transport");
                    }
                }
                Ok(gap)
            })();
            if let Some(e) = transport_err {
                return Err(e);
            }
            Ok(match res {
                Ok(g) => g,
                Err(e) => Some(match Error::from_anyhow(&e) {
                    Some(Error::Limit) => "limit",
                    _ => "invalid_sheet",
                }),
            })
        },
    )
}

fn address(y: u32, x: u32) -> Result<String> {
    Ok(format!("{}{}", column(x + 1)?, y + 1))
}

struct Sheet {
    cells: BTreeMap<(u32, u32), (usize, usize)>,
    origins: BTreeMap<(u32, u32), (u32, u32)>,
    hidden: BTreeSet<u32>,
    cols: [bool; 256],
    gap: Option<&'static str>,
}

impl Sheet {
    fn parse(raw: &[u8], start: usize, spans: &[Span]) -> Result<Self> {
        let mut sheet = Self {
            cells: BTreeMap::new(),
            origins: BTreeMap::new(),
            hidden: BTreeSet::new(),
            cols: [false; 256],
            gap: None,
        };
        let mut printer = false;
        let mut at = start;
        ensure!(record(raw, start)?.id == 0x809, "sheet BOF");
        loop {
            let r = record(raw, at)?;
            let d = r.body;
            match r.id {
                10 => break,
                0x3c if printer => {} // CONTINUE of printer settings only
                0x207 => {
                    sheet.gap.get_or_insert("biff_formula_projection");
                }
                0x809 if at == start && u16_at(d, 2)? == 0x10 => {}
                0x208 => {
                    if u16_at(d, 12)? & 32 != 0 {
                        sheet.hidden.insert(u16_at(d, 0)? as u32);
                    }
                }
                0x7d => {
                    let a = u16_at(d, 0)? as usize;
                    let b = (u16_at(d, 2)? as usize).min(255);
                    if a <= b {
                        sheet.cols[a..=b].fill(u16_at(d, 8)? & 1 != 0);
                    }
                }
                0x203 | 0x204 | 0xfd | 0x205 | 0x27e | 6 | 0xbd | 0x201 | 0xbe => {
                    let row = u16_at(d, 0)? as u32;
                    let col = u16_at(d, 2)? as u32;
                    let stride = if r.id == 0xbd { 6 } else { 2 };
                    let last = if matches!(r.id, 0xbd | 0xbe) {
                        let last = u16_at(d, d.len().checked_sub(2).context("MUL record")?)? as u32;
                        ensure!(
                            last >= col && d.len() == 6 + stride * (last - col + 1) as usize,
                            "MUL record"
                        );
                        last
                    } else {
                        col
                    };
                    ensure!(last < 256, "BIFF column");
                    for x in col..=last {
                        let xf = 4 + stride * (x - col) as usize;
                        ensure!(sheet.cells.len() < 300000, Error::Limit);
                        ensure!(
                            sheet.cells.insert((row, x), (at, xf)).is_none(),
                            "duplicate cell"
                        );
                    }
                }
                // Worksheet bookkeeping, print and view settings, and indexed records above.
                0xc..=0x11
                | 0x14
                | 0x15
                | 0x1b
                | 0x1d
                | 0x26..=0x2b
                | 0x4d
                | 0x55
                | 0x5f
                | 0x80..=0x84
                | 0x99
                | 0xa0
                | 0xa1
                | 0xd7
                | 0xe5
                | 0xef
                | 0x200
                | 0x20b
                | 0x225
                | 0x23e
                | 0x862
                | 0x867
                | 0x88b
                | 0x89c => {}
                0xec | 0x1c | 0x5d | 0x1b6 => sheet.gap = Some("biff_drawing_or_note"),
                _ => {
                    sheet.gap.get_or_insert("biff_projection");
                }
            }
            printer = r.id == 0x4d || (printer && r.id == 0x3c);
            at = r.end;
        }
        let mut budget = 300000;
        for &[top, bottom, left, right] in spans {
            let area = (bottom - top + 1) * (right - left + 1);
            ensure!(area <= budget, Error::Limit);
            budget -= area;
            for y in top..=bottom {
                for (&point, _) in sheet.cells.range((y, left)..=(y, right)) {
                    ensure!(
                        sheet.origins.insert(point, (top, left)).is_none(),
                        "overlap"
                    );
                }
            }
        }
        Ok(sheet)
    }
}

fn display_text(kind: &str, cache: &Value, width: Option<usize>) -> Option<String> {
    let s = cache["lexeme"].as_str()?;
    match kind {
        "str" | "e" => Some(s.into()),
        "n" if s.bytes().all(|c| c.is_ascii_digit()) => {
            let width = width?;
            Some(format!("{s:0>width$}"))
        }
        _ => None,
    }
}

// Decode RK before applying the XF. A scaled integer and a scaled double
// both use the low bit, but only the former needs sign extension.
// Integer RKs are formatted exactly without going through f64.
fn rk_lexeme(b: &[u8]) -> Result<(bool, String)> {
    let n = number(b, 0)? as u32;
    if n & 2 != 0 {
        let i = (n as i32) >> 2;
        if n & 1 != 0 {
            let sign = if i < 0 { "-" } else { "" };
            let abs = (i as i64).unsigned_abs();
            let whole = abs / 100;
            let frac = abs % 100;
            let s = if frac == 0 {
                format!("{sign}{whole}")
            } else if frac.is_multiple_of(10) {
                format!("{sign}{whole}.{}", frac / 10)
            } else {
                format!("{sign}{whole}.{frac:02}")
            };
            return Ok((i != 0, s));
        }
        return Ok((true, i.to_string()));
    }
    let v = f64::from_bits(((n & !3) as u64) << 32);
    let v = if n & 1 != 0 { v / 100.0 } else { v };
    ensure!(v.is_finite(), "non-finite");
    Ok((true, v.to_string()))
}

fn value(
    r: &Record<'_>,
    xf: usize,
    fmt: Option<u16>,
    projected: Option<&Data>,
) -> Result<(&'static str, Value)> {
    let b = r.body.get(xf + 2..).context("value")?;
    let absent = json!({"state":"absent"});
    let text = || match projected {
        Some(Data::String(s)) if s.is_empty() => ("str", json!({"state":"empty_string"})),
        Some(Data::String(s)) => ("str", json!({"state":"present","lexeme":s})),
        _ => ("str", absent.clone()),
    };
    let flag = |error: bool, v: u8| -> Result<_> {
        if error {
            let name = match v {
                0 => "#NULL!",
                7 => "#DIV/0!",
                15 => "#VALUE!",
                23 => "#REF!",
                29 => "#NAME?",
                36 => "#NUM!",
                42 => "#N/A",
                43 => "#GETTING_DATA",
                _ => bail!("error code"),
            };
            Ok(("e", json!({"state":"error","lexeme":name})))
        } else {
            ensure!(v <= 1, "boolean");
            Ok(("b", json!({"state":"present","lexeme":v.to_string()})))
        }
    };
    let lexeme = match r.id {
        0xbe | 0x201 => return Ok(("blank", absent)),
        0xfd | 0x204 => return Ok(text()),
        0x205 if b.len() == 2 && b[1] <= 1 => return flag(b[1] == 1, b[0]),
        0xbd | 0x27e => {
            let (_, s) = rk_lexeme(b)?;
            s
        }
        6 if b.get(6..8) == Some(&[255, 255]) => {
            return match b[0] {
                0 => Ok(text()),
                1 | 2 => flag(b[0] == 2, b[2]),
                3 => Ok(("str", json!({"state":"empty_string"}))),
                _ => bail!("formula cache"),
            };
        }
        6 | 0x203 => {
            let n = f64::from_le_bytes(b.get(..8).context("Xnum")?.try_into()?);
            ensure!(n.is_finite(), "non-finite");
            n.to_string()
        }
        _ => bail!("cell type"),
    };
    let date =
        matches!(fmt, Some(14..=22 | 45..=47)) || matches!(projected, Some(Data::DateTime(_)));
    Ok((
        if date { "d" } else { "n" },
        json!({"state":"present","lexeme":lexeme}),
    ))
}

// BIFF8 rgce offsets are relative to the token stream. Ref and Area in a
// FORMULA store coordinates even when the copy-relative flags are set.
// Omit the projection for unknown operators, shared and 3D references.
fn local_refs(tokens: &[u8]) -> Option<Vec<Value>> {
    let mut at = 0;
    let mut depth = 0usize;
    let mut refs = vec![];
    while at < tokens.len() {
        let t = &tokens[at..];
        let (size, args) = match t[0] {
            0x44 | 0x25 => {
                let area = t[0] == 0x25;
                let size = if area { 9 } else { 5 };
                let mut endpoints = vec![];
                for i in 0..=usize::from(area) {
                    let y = u16_at(t, 1 + 2 * i).ok()?;
                    let x = u16_at(t, size - 2 * (1 + usize::from(area) - i)).ok()?;
                    if x & 0x3f00 != 0 {
                        return None;
                    }
                    endpoints.push(json!({"cell":address(y.into(),(x&255).into()).ok()?,
                        "relative_row":x&0x8000!=0,"relative_col":x&0x4000!=0}));
                }
                refs.push(json!({"range":[at,at+size],"endpoints":endpoints}));
                (size, 0)
            }
            0x1e => (3, 0),
            0x1f => (9, 0),
            0x03..=0x0e => (1, 2),
            0x12..=0x15 => (1, 1),
            0x19 if t.get(1..4) == Some(&[0x10, 0, 0]) => (4, 1),
            _ => return None,
        };
        t.get(..size)?;
        depth = depth.checked_sub(args)? + 1;
        at += size;
    }
    (depth == 1 && !refs.is_empty()).then_some(refs)
}

#[test]
fn local_reference_boundaries() {
    let area = local_refs(&[0x25, 0, 0, 2, 0, 0, 0x80, 1, 0x40, 0x19, 0x10, 0, 0]).unwrap();
    assert_eq!(
        area[0],
        json!({"range":[0,9],"endpoints":[
            {"cell":"A1","relative_row":true,"relative_col":false},
            {"cell":"B3","relative_row":false,"relative_col":true}
        ]})
    );
    for invalid in [
        &[0x5a, 0, 0, 1, 0, 1, 0][..],
        &[0x44, 1, 0, 1],
        &[0x44, 0, 0, 1, 1],
        &[0x44, 0, 0, 0, 0, 3],
        &[0x44, 0, 0, 0, 0, 0x17, 0, 0],
    ] {
        assert!(local_refs(invalid).is_none());
    }
}

#[test]
fn biff_short_mul_record_is_error_not_panic() {
    let mut raw = vec![];
    // BOF worksheet (0x0809, len 4, vers 0x0600, type 0x0010)
    raw.extend_from_slice(&0x0809u16.to_le_bytes());
    raw.extend_from_slice(&4u16.to_le_bytes());
    raw.extend_from_slice(&0x0600u16.to_le_bytes());
    raw.extend_from_slice(&0x0010u16.to_le_bytes());
    // Truncated MULRK (0x00bd, len 1 < 2)
    raw.extend_from_slice(&0x00bdu16.to_le_bytes());
    raw.extend_from_slice(&1u16.to_le_bytes());
    raw.push(0);
    assert!(Sheet::parse(&raw, 0, &[]).is_err());
}

#[test]
fn rk_integer_scaling_is_exact() {
    let rk_pos = (((12345i32 << 2) | 3) as u32).to_le_bytes();
    assert_eq!(rk_lexeme(&rk_pos).unwrap().1, "123.45");
    let rk_neg = (((-50i32 << 2) | 3) as u32).to_le_bytes();
    assert_eq!(rk_lexeme(&rk_neg).unwrap().1, "-0.5");
    let rk_zero = 3u32.to_le_bytes();
    assert_eq!(rk_lexeme(&rk_zero).unwrap().1, "0");
}
