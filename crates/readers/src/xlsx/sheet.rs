use crate::{
    markup::*,
    opc::{Workbook, field},
};
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use std::collections::HashMap;
use unidock_model::Error;
use unidock_model::{anchor, column, coordinate};

const MAX_SHARED_FORMULAS: usize = 65_536;

struct SharedFormulaMeta {
    master_cell: String,
    master_anchor: String,
    span: Span,
}

fn flag(v: &Value) -> bool {
    matches!(v.as_str(), Some("1" | "true"))
}
/// Validates an exact decimal lexeme strictly without passing through `f64`.
fn is_valid_decimal_lexeme(s: &str) -> bool {
    if s.is_empty() || s.len() > 256 {
        return false;
    }
    let body = s
        .strip_prefix('-')
        .or_else(|| s.strip_prefix('+'))
        .unwrap_or(s);
    if body.is_empty() {
        return false;
    }
    let (mantissa, exp) = match body.split_once(['e', 'E']) {
        Some((m, e)) => (m, Some(e)),
        None => (body, None),
    };
    let (int_p, frac_p) = match mantissa.split_once('.') {
        Some((i, f)) => (i, Some(f)),
        None => (mantissa, None),
    };
    let int_ok = int_p.bytes().all(|b| b.is_ascii_digit());
    let frac_ok = frac_p.is_none_or(|f| f.bytes().all(|b| b.is_ascii_digit()));
    let has_digit = !int_p.is_empty() || frac_p.is_some_and(|f| !f.is_empty());
    let exp_ok = exp.is_none_or(|e| {
        let eb = e
            .strip_prefix('-')
            .or_else(|| e.strip_prefix('+'))
            .unwrap_or(e);
        !eb.is_empty() && eb.bytes().all(|b| b.is_ascii_digit())
    });
    int_ok && frac_ok && has_digit && exp_ok
}

fn cache(kind: &str, value: Option<String>) -> Value {
    let Some(s) = value else {
        return json!({"state":"absent"});
    };
    if s.is_empty() {
        return json!({"state":if matches!(kind,"str"|"inlineStr"){"empty_string"}else{"empty"}});
    }
    let state = match kind {
        "e" => "error",
        "b" if !matches!(s.as_str(), "0" | "1" | "true" | "false") => "invalid",
        "n" if !is_valid_decimal_lexeme(&s) => "invalid",
        _ => "present",
    };
    json!({"state":state,"lexeme":s})
}
struct Span {
    raw: String,
    left: u32,
    right: u32,
    top: u32,
    bottom: u32,
}
impl Span {
    fn parse(raw: &str) -> Result<Self> {
        let (a, b) = raw.split_once(':').unwrap_or((raw, raw));
        let (left, top) = coordinate(a)?;
        let (right, bottom) = coordinate(b)?;
        ensure!(left <= right && top <= bottom, "range");
        Ok(Self {
            raw: raw.to_owned(),
            left,
            right,
            top,
            bottom,
        })
    }
    fn has(&self, col: u32, row: u32) -> bool {
        (self.left..=self.right).contains(&col) && (self.top..=self.bottom).contains(&row)
    }
}

// Merge definitions follow sheetData. Index spans and shared masters first,
// then sweep only ranges intersecting the current row. Never expand a rectangle.
pub fn rows(
    data: &[u8],
    book: &Workbook,
    sheet: &Value,
    part: &str,
    mut emit: impl FnMut(Value) -> Result<()>,
) -> Result<()> {
    let mut hidden = [false; 16385];
    let mut masters: HashMap<u32, SharedFormulaMeta> = HashMap::new();
    let mut merges = Vec::new();
    let mut address = None;
    let mut cols = vec![];
    let mut auto_filter: Option<String> = None;
    let mut first = true;
    let mut sheet_data = false;
    scan(data, MAIN, "worksheet", |t, _| {
        match t {
            Token::Start("sheetData", _) => {
                ensure!(!sheet_data, "sheetData");
                sheet_data = true;
            }
            Token::Start("autoFilter", a) => {
                if let Some(r) = a["ref"].as_str() {
                    auto_filter = Some(r.to_owned());
                }
            }
            Token::Start("col", a) => {
                let l = field(&a, "min")?.parse::<usize>()?;
                let r = field(&a, "max")?.parse::<usize>()?;
                ensure!(l > 0 && l <= r && r <= 16384 && cols.len() < 16384, "col");
                hidden[l..=r].fill(flag(&a["hidden"]));
                cols.push(a);
            }
            Token::Start("mergeCell", a) => {
                ensure!(merges.len() < 100000, Error::Limit);
                merges
                    .try_reserve(1)
                    .map_err(|_| anyhow::anyhow!(Error::Limit))?;
                merges.push(Span::parse(field(&a, "ref")?)?);
            }
            Token::Start("c", a) => address = Some(a),
            Token::Start("f", a) if a["t"] == "shared" && a["ref"].is_string() => {
                let name = field(address.as_ref().context("missing cell")?, "r")?;
                let (x, y) = coordinate(name)?;
                let span = Span::parse(field(&a, "ref")?)?;
                let si = field(&a, "si")?.parse::<u32>()?;
                ensure!(masters.len() < MAX_SHARED_FORMULAS, Error::Limit);
                ensure!(
                    span.has(x, y)
                        && masters
                            .insert(
                                si,
                                SharedFormulaMeta {
                                    master_cell: name.to_owned(),
                                    master_anchor: anchor(part, y),
                                    span,
                                }
                            )
                            .is_none(),
                    Error::FormulaConflict
                );
            }
            _ => {}
        }
        Ok(())
    })?;
    ensure!(sheet_data, "sheetData");
    merges.sort_by_key(|s| s.top);
    let mut next = merges.iter().peekable();
    let mut active: Vec<&Span> = vec![];
    let (mut row, mut col, mut start, mut row_start) = (0u32, 0u32, 0, 0);
    let (mut cell, mut block) = (Value::Null, Value::Null);
    let mut text = String::new();
    let (mut target, mut value, mut saw_is) = (None, None, false);
    let (mut phonetic, mut inside) = (false, false);
    let mut cell_cm: Option<usize> = None;
    let mut spill_anchors = serde_json::Map::new();
    let mut cost = 0usize;
    scan(data, MAIN, "worksheet", |t, pos| {
        match t {
            Token::Start("sheetData", _) => inside = true,
            Token::End("sheetData") => inside = false,
            Token::Start("row", a) => {
                ensure!(inside && block.is_null(), "row");
                let r = a["r"]
                    .as_str()
                    .map(str::parse)
                    .transpose()?
                    .unwrap_or(row + 1);
                ensure!(r > row && r <= 1048576, "duplicate row");
                row = r;
                col = 0;
                row_start = pos;
                cost = 0;
                active.retain(|s| s.bottom >= row);
                while let Some(s) = next.next_if(|s| s.top <= row) {
                    if s.bottom >= row {
                        active.push(s)
                    }
                }
                active.sort_by_key(|s| s.left);
                ensure!(
                    active.windows(2).all(|p| p[0].right < p[1].left),
                    "merge conflict"
                );
                block = json!({"row":row,"attrs":a,"hidden":flag(&a["hidden"]),"cells":{},"raw":{},"ranges":{},"strings":{},"sst":{},"merges":active.iter().filter(|s|s.top==row).map(|s|&s.raw).collect::<Vec<_>>()});
                if first {
                    block["columns"] = Value::Array(std::mem::take(&mut cols));
                    block["merge_spans"] = json!(merges.iter().map(|s| &s.raw).collect::<Vec<_>>());
                    if let Some(af) = auto_filter.take() {
                        block["auto_filter"] = json!(af);
                    }
                    first = false;
                }
            }
            Token::Start("c", a) => {
                ensure!(inside && cell.is_null() && !block.is_null(), "nested cell");
                start = pos;
                let addr = match a["r"].as_str() {
                    Some(s) => s.to_owned(),
                    None => format!("{}{row}", column(col + 1)?),
                };
                let (x, r) = coordinate(&addr)?;
                ensure!(
                    r == row && block["cells"][&addr].is_null(),
                    "duplicate cell"
                );
                col = x;
                let style = a["s"].as_str().map(str::parse::<usize>).transpose()?;
                ensure!(
                    style.is_none_or(|s| s < book.styles.max(1)),
                    Error::InvalidStyle
                );
                let origin = active
                    .get(active.partition_point(|s| s.right < col))
                    .filter(|s| s.has(col, row))
                    .and_then(|s| s.raw.split(':').next());
                let kind = a["t"].as_str().unwrap_or("n");
                ensure!(
                    matches!(kind, "n" | "b" | "s" | "e" | "str" | "inlineStr" | "d"),
                    "cell type"
                );
                cell_cm = a["cm"].as_str().map(str::parse::<usize>).transpose()?;
                cell = json!({"v":1,"cell":addr,"type":kind,"style":style,"formula":null,"cache":null,"raw_ref":addr,
                    "visibility":{"sheet":sheet["visibility"],"row":block["hidden"],"col":hidden[col as usize]},
                    "master_cell":null,"master_anchor":null,"sst_index":null,"merge_origin":origin});
            }
            Token::Start("rPh", _) => phonetic = true,
            Token::End("rPh") => phonetic = false,
            Token::Start("is", _) if !cell.is_null() && !phonetic => {
                saw_is = true;
            }
            Token::Start(tag @ ("v" | "t" | "f"), a) if !cell.is_null() && !phonetic => {
                ensure!(
                    target.is_none() && (tag != "v" || value.is_none()),
                    "duplicate cache"
                );
                target = Some(tag == "f");
                text.clear();
                if tag == "f" {
                    ensure!(cell["formula"].is_null(), "duplicate formula");
                    if a["t"] == "shared" {
                        let meta = masters
                            .get(&field(&a, "si")?.parse::<u32>()?)
                            .context(Error::FormulaConflict)?;
                        ensure!(meta.span.has(col, row), Error::FormulaConflict);
                        cell["master_cell"] = json!(meta.master_cell);
                        cell["master_anchor"] = json!(meta.master_anchor);
                    }
                    cell["formula"] = json!({"source":"","attributes":a});
                }
            }
            Token::Text(s) if target.is_some() => text.push_str(&s),
            Token::End("v" | "t" | "f") if target.is_some() => {
                if target.take() == Some(true) {
                    if cell["formula"]["attributes"]["t"] == "shared" {
                        ensure!(
                            (cell["master_cell"] == cell["cell"]) != text.is_empty(),
                            Error::FormulaConflict
                        );
                    }
                    cell["formula"]["source"] = json!(text)
                } else {
                    value.get_or_insert_with(String::new).push_str(&text)
                }
            }
            Token::End("c") => {
                let addr = field(&cell, "cell")?.to_owned();
                cost += pos - start + 400;
                if cell["type"] == "s" {
                    let idx = value
                        .as_deref()
                        .context(Error::MissingString)?
                        .parse::<usize>()?;
                    let s = book.strings.get_cow(idx)?;
                    cost += s.len();
                    ensure!(cost <= 12 << 20, Error::Limit);
                    block["strings"][&addr] = json!(s.as_ref());
                    block["sst"][&addr] = json!(book.ranges[idx]);
                    cell["sst_index"] = json!(idx);
                }
                let raw_val = value
                    .take()
                    .or_else(|| (cell["type"] == "inlineStr" && saw_is).then(String::new));
                saw_is = false;
                if let Some(cm) = cell_cm.take()
                    && book.cell_metadata.is_dynamic_array(cm)
                {
                    let fref = cell["formula"]["attributes"]["ref"].clone();
                    spill_anchors.insert(
                        addr.clone(),
                        json!({"cm": cm, "dynamic_array": true, "ref": fref}),
                    );
                }
                cell["cache"] = cache(field(&cell, "type")?, raw_val);
                block["raw"][&addr] = json!(std::str::from_utf8(&data[start..pos])?);
                block["ranges"][&addr] = json!([start, pos]);
                block["cells"][addr] = cell.take();
            }
            Token::End("row") => {
                ensure!(cell.is_null(), "row");
                if !spill_anchors.is_empty() {
                    block["spill_anchors"] = Value::Object(std::mem::take(&mut spill_anchors));
                }
                block["range"] = json!([row_start, pos]);
                emit(block.take())?;
            }
            _ => {}
        }
        Ok(())
    })?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn emits_auto_filter_on_first_row_block() {
        let xml = format!(
            r#"<worksheet xmlns="{MAIN}"><sheetData><row r="1"><c r="A1"><v>1</v></c></row></sheetData><autoFilter ref="A1:D10"/></worksheet>"#
        );
        let mut captured = Vec::new();
        rows(
            xml.as_bytes(),
            &Workbook::default(),
            &json!({"visibility":"visible"}),
            "sheet1",
            |r| {
                captured.push(r);
                Ok(())
            },
        )
        .unwrap();
        assert_eq!(captured.len(), 1);
        assert_eq!(captured[0]["auto_filter"], "A1:D10");
    }

    #[test]
    fn numeric_cache_preserves_large_exact_decimals_and_rejects_non_numeric() {
        assert_eq!(cache("n", Some("1e500".into()))["state"], "present");
        assert_eq!(
            cache("n", Some("-123456789012345678901234567890.0001".into()))["state"],
            "present"
        );
        assert_eq!(cache("n", Some("NaN".into()))["state"], "invalid");
        assert_eq!(cache("n", Some("inf".into()))["state"], "invalid");
        assert_eq!(cache("n", Some("1.2.3".into()))["state"], "invalid");
    }
}
