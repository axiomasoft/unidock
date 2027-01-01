//! Native streaming ODF 1.2-1.4 spreadsheet reader (`quick-xml`, zero `f64`).

mod cell;
mod styles;

#[allow(unused_imports)]
pub(crate) use styles::is_valid_decimal_lexeme;

use super::*;
use cell::PendingCell;
use styles::{OdsStyles, attr_local};
use unidock_model::{Error, column};

const MAX_RLE_NONEMPTY_ROWS: usize = 10_000;
const MAX_RLE_NONEMPTY_COLS: usize = 1_024;
const MAX_SHEET_CELLS: usize = 250_000;
const MAX_MERGES: usize = 100_000;
const MAX_COLS: u32 = 16_384;
const MAX_ROWS: u32 = 1_048_576;

struct OdsSheet {
    name: String,
    visibility: &'static str,
    rows: Vec<Value>,
    gap: Option<&'static str>,
}

fn parse_content_sheets(pkg: &Package, prefix: &str) -> Result<Vec<OdsSheet>> {
    let mut styles = OdsStyles::default();
    if let Ok(styles_xml) = pkg.get("styles.xml") {
        styles.parse_xml(styles_xml)?;
    }
    let content_xml = pkg.get("content.xml")?;
    styles.parse_xml(content_xml)?;

    let mut sheets = Vec::new();
    let mut cur_sheet: Option<OdsSheet> = None;
    let mut cur_row_idx: u32 = 1;
    let mut cur_row_repeat: u32 = 1;
    let mut cur_row_hidden = false;
    let mut cur_row_cells: Vec<PendingCell> = Vec::new();
    let mut in_row = false;
    let mut cur_cell: Option<PendingCell> = None;
    let mut col_hidden: Vec<bool> = Vec::new();
    let mut active_merges: Vec<(u32, u32, u32, u32, String)> = Vec::new();
    let mut sheet_cells_emitted: usize = 0;
    let mut total_merges: usize = 0;
    let _ = prefix;

    walk(
        content_xml,
        |_, tok, pos| {
            match tok {
                Token::Start("table", a) if cur_sheet.is_none() => {
                    let name = attr_local(&a, "name").unwrap_or("Sheet").to_owned();
                    let style_name = attr_local(&a, "style-name").unwrap_or("");
                    let hidden = styles
                        .hidden_tables
                        .get(style_name)
                        .copied()
                        .unwrap_or(false);
                    cur_sheet = Some(OdsSheet {
                        name,
                        visibility: if hidden { "hidden" } else { "visible" },
                        rows: Vec::new(),
                        gap: None,
                    });
                    cur_row_idx = 1;
                    col_hidden.clear();
                    active_merges.clear();
                    sheet_cells_emitted = 0;
                    total_merges = 0;
                }
                Token::End("table") => {
                    if let Some(sheet) = cur_sheet.take() {
                        sheets.push(sheet);
                    }
                }
                Token::Start("table-column", a) if cur_sheet.is_some() && !in_row => {
                    let rep = attr_local(&a, "number-columns-repeated")
                        .map(str::parse::<u32>)
                        .transpose()?
                        .unwrap_or(1);
                    let style_name = attr_local(&a, "style-name").unwrap_or("");
                    let hidden =
                        matches!(attr_local(&a, "visibility"), Some("collapse" | "filter"))
                            || styles.hidden_cols.get(style_name).copied().unwrap_or(false);
                    let take = (rep as usize)
                        .min(MAX_COLS as usize - col_hidden.len().min(MAX_COLS as usize));
                    if hidden {
                        col_hidden.resize(col_hidden.len() + take, true);
                    } else if col_hidden.len() + take <= MAX_COLS as usize {
                        col_hidden.resize(col_hidden.len() + take, false);
                    }
                }
                Token::Start("table-row", a) if cur_sheet.is_some() => {
                    in_row = true;
                    cur_row_cells.clear();
                    cur_row_repeat = attr_local(&a, "number-rows-repeated")
                        .map(str::parse::<u32>)
                        .transpose()?
                        .unwrap_or(1);
                    let style_name = attr_local(&a, "style-name").unwrap_or("");
                    cur_row_hidden =
                        matches!(attr_local(&a, "visibility"), Some("collapse" | "filter"))
                            || styles.hidden_rows.get(style_name).copied().unwrap_or(false);
                }
                Token::Start("table-cell", a) if in_row => {
                    let mut cell = PendingCell::from_attrs(&a, false)?;
                    cell.raw_span = (pos, pos);
                    cur_cell = Some(cell);
                }
                Token::Start("covered-table-cell", a) if in_row => {
                    let mut cell = PendingCell::from_attrs(&a, true)?;
                    cell.raw_span = (pos, pos);
                    cur_cell = Some(cell);
                }
                Token::Start("p", _) => {
                    if let Some(c) = cur_cell.as_mut() {
                        c.cur_para = Some(String::new());
                    }
                }
                Token::Text(s) => {
                    if let Some(c) = cur_cell.as_mut()
                        && let Some(p) = c.cur_para.as_mut()
                    {
                        p.push_str(&s);
                    }
                }
                Token::End("p") => {
                    if let Some(c) = cur_cell.as_mut()
                        && let Some(p) = c.cur_para.take()
                    {
                        c.text_paras.push(p);
                    }
                }
                Token::End("table-cell" | "covered-table-cell") if in_row => {
                    if let Some(mut c) = cur_cell.take() {
                        c.raw_span.1 = pos;
                        cur_row_cells.push(c);
                    }
                }
                Token::End("table-row") if in_row => {
                    in_row = false;
                    let Some(sheet) = cur_sheet.as_mut() else {
                        return Ok(());
                    };
                    if sheet.gap.is_some() {
                        return Ok(());
                    }
                    if cur_row_cells.iter().all(PendingCell::is_empty) {
                        cur_row_idx = cur_row_idx.saturating_add(cur_row_repeat);
                        active_merges.retain(|m| m.1 >= cur_row_idx);
                        return Ok(());
                    }
                    if cur_row_repeat as usize > MAX_RLE_NONEMPTY_ROWS {
                        sheet.gap = Some("ods_rle_limit");
                        return Ok(());
                    }
                    for _ in 0..cur_row_repeat {
                        if cur_row_idx > MAX_ROWS {
                            sheet.gap = Some("ods_rle_limit");
                            return Ok(());
                        }
                        active_merges.retain(|m| m.1 >= cur_row_idx);
                        let mut cells_map = serde_json::Map::new();
                        let mut raw_map = serde_json::Map::new();
                        let mut strings_map = serde_json::Map::new();
                        let mut factors_map = serde_json::Map::new();
                        let mut merges_started = Vec::new();
                        let mut col_idx: u32 = 1;
                        for pc in &cur_row_cells {
                            if pc.is_empty() {
                                col_idx = col_idx.saturating_add(pc.repeat);
                                continue;
                            }
                            if pc.repeat as usize > MAX_RLE_NONEMPTY_COLS {
                                sheet.gap = Some("ods_rle_limit");
                                return Ok(());
                            }
                            for _ in 0..pc.repeat {
                                if col_idx > MAX_COLS {
                                    sheet.gap = Some("ods_rle_limit");
                                    return Ok(());
                                }
                                let addr = format!("{}{}", column(col_idx)?, cur_row_idx);
                                if pc.col_span > 1 || pc.row_span > 1 {
                                    total_merges += 1;
                                    ensure!(total_merges <= MAX_MERGES, Error::Limit);
                                    let r_end = cur_row_idx
                                        .saturating_add(pc.row_span.saturating_sub(1))
                                        .min(MAX_ROWS);
                                    let c_end = col_idx
                                        .saturating_add(pc.col_span.saturating_sub(1))
                                        .min(MAX_COLS);
                                    let end_addr = format!("{}{}", column(c_end)?, r_end);
                                    merges_started.push(format!("{addr}:{end_addr}"));
                                    active_merges.push((
                                        cur_row_idx,
                                        r_end,
                                        col_idx,
                                        c_end,
                                        addr.clone(),
                                    ));
                                }
                                let origin = if pc.covered || pc.col_span > 1 || pc.row_span > 1 {
                                    active_merges
                                        .iter()
                                        .find(|m| {
                                            cur_row_idx >= m.0
                                                && cur_row_idx <= m.1
                                                && col_idx >= m.2
                                                && col_idx <= m.3
                                        })
                                        .map(|m| m.4.clone())
                                } else {
                                    None
                                };
                                let chidden = col_hidden
                                    .get((col_idx - 1) as usize)
                                    .copied()
                                    .unwrap_or(false);
                                let (cell_json, str_val) = pc.build_cell(
                                    &addr,
                                    sheet.visibility,
                                    cur_row_hidden,
                                    chidden,
                                    origin,
                                );
                                if let Some(s) = str_val {
                                    strings_map.insert(addr.clone(), json!(s));
                                }
                                if let Some(st_name) = &pc.style_name
                                    && let Some(factor) = styles.display_factor_for(st_name)
                                {
                                    factors_map.insert(addr.clone(), json!(factor));
                                }
                                let raw_bytes = content_xml
                                    .get(pc.raw_span.0..pc.raw_span.1)
                                    .context(Error::Ambiguous)?;
                                let raw_slice = std::str::from_utf8(raw_bytes)?;
                                ensure!(!raw_slice.is_empty(), Error::Ambiguous);
                                raw_map.insert(addr.clone(), json!(raw_slice));
                                cells_map.insert(addr, cell_json);
                                sheet_cells_emitted += 1;
                                if sheet_cells_emitted > MAX_SHEET_CELLS {
                                    sheet.gap = Some("ods_rle_limit");
                                    return Ok(());
                                }
                                col_idx += 1;
                            }
                        }
                        if !cells_map.is_empty() {
                            let mut row_obj = json!({
                                "row": cur_row_idx,
                                "hidden": cur_row_hidden,
                                "cells": cells_map,
                                "raw": raw_map,
                                "strings": strings_map,
                                "merges": merges_started,
                            });
                            if !factors_map.is_empty() {
                                row_obj["display_factors"] = Value::Object(factors_map);
                            }
                            sheet.rows.push(row_obj);
                        }
                        cur_row_idx += 1;
                    }
                }
                _ => {}
            }
            Ok(())
        },
        None,
    )?;
    ensure!(!sheets.is_empty(), Error::Ambiguous);
    Ok(sheets)
}

pub(super) fn ods_parts(pkg: &Package, prefix: &str) -> Result<Vec<TextPart>> {
    let sheets = parse_content_sheets(pkg, prefix)?;
    let mut parts = Vec::new();
    for sheet in sheets {
        let label = if prefix.is_empty() {
            sheet.name.clone()
        } else {
            format!("{prefix}#{}", sheet.name)
        };
        let mut part = TextPart::new(&label);
        part.gap = sheet.gap;
        for row in sheet.rows {
            ensure!(part.records.len() < 50_000, Error::Limit);
            part.records.push(row);
        }
        parts.push(part);
    }
    Ok(parts)
}

pub(crate) fn ods(pkg: &Package, emit: Option<&mut Emit>) -> Result<Value> {
    let mut sheets = parse_content_sheets(pkg, "")?;
    let mut inventory = json!(pkg.inventory);
    if let Some(first) = inventory.get_mut(0)
        && let Some(obj) = first.as_object_mut()
    {
        obj.insert("profile".into(), json!("ods"));
    }
    let mut locators = Vec::new();
    for (i, s) in sheets.iter().enumerate() {
        locators.push(json!({
            "part": format!("sheet{}", i + 1),
            "format": "ods",
            "name": s.name,
            "path": "content.xml",
            "visibility": s.visibility,
            "ordinal": i,
            "grouped": true,
        }));
    }
    locators[0]["package"] = inventory.clone();
    let catalog = json!({
        "format": "ods",
        "inventory": inventory,
        "sheets": locators,
        "styles": 0,
        "strings": 0,
    });
    deliver(catalog, emit, |i, _, blocks| {
        for row in sheets[i].rows.drain(..) {
            blocks.push(row)?;
        }
        Ok(sheets[i].gap)
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Cursor, Write};

    #[test]
    fn zero_col_or_row_span_does_not_underflow_or_panic() -> Result<()> {
        let content = br#"<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">
            <office:body><office:spreadsheet><table:table table:name="S1">
                <table:table-row>
                    <table:table-cell table:number-columns-spanned="0" table:number-rows-spanned="2" office:value-type="string"><text:p>A</text:p></table:table-cell>
                    <table:table-cell table:number-columns-spanned="2" table:number-rows-spanned="0" office:value-type="string"><text:p>B</text:p></table:table-cell>
                </table:table-row>
            </table:table></office:spreadsheet></office:body>
        </office:document-content>"#;
        let mut w = zip::ZipWriter::new(Cursor::new(vec![]));
        w.start_file("mimetype", zip::write::SimpleFileOptions::default())?;
        w.write_all(b"application/vnd.oasis.opendocument.spreadsheet")?;
        w.start_file("content.xml", zip::write::SimpleFileOptions::default())?;
        w.write_all(content)?;
        let raw = w.finish()?.into_inner();
        let mut scratch = vec![0u8; 65536];
        let pkg = crate::archive::unpack(&raw, &mut scratch)?;
        let out = ods(&pkg, None)?;
        assert_eq!(out["format"], "ods");
        Ok(())
    }
}
