//! Native streaming ODF 1.2-1.4 spreadsheet reader (`quick-xml`, zero `f64`).

use super::*;
use std::collections::HashMap;
use unidock_model::{Error, column};

const MAX_RLE_NONEMPTY_ROWS: usize = 10_000;
const MAX_RLE_NONEMPTY_COLS: usize = 1_024;
const MAX_SHEET_CELLS: usize = 250_000;
const MAX_MERGES: usize = 100_000;
const MAX_COLS: u32 = 16_384;
const MAX_ROWS: u32 = 1_048_576;

#[derive(Default, Clone)]
struct DataStyle {
    display_factor: Option<String>,
}

#[derive(Default)]
struct OdsStyles {
    data_styles: HashMap<String, DataStyle>,
    style_to_data: HashMap<String, String>,
    hidden_tables: HashMap<String, bool>,
    hidden_rows: HashMap<String, bool>,
    hidden_cols: HashMap<String, bool>,
}

impl OdsStyles {
    fn display_factor_for(&self, style_name: &str) -> Option<&str> {
        let ds_name = self.style_to_data.get(style_name)?;
        self.data_styles.get(ds_name)?.display_factor.as_deref()
    }

    fn parse_xml(&mut self, bytes: &[u8]) -> Result<()> {
        let mut cur_data_name: Option<String> = None;
        let mut cur_style_name: Option<String> = None;
        let mut cur_family: Option<String> = None;
        walk(
            bytes,
            |_, tok, _| {
                match tok {
                    Token::Start(
                        "number-style" | "currency-style" | "percentage-style" | "date-style"
                        | "time-style",
                        a,
                    ) => {
                        if let Some(name) = attr_local(&a, "name") {
                            let name = name.to_owned();
                            self.data_styles.insert(name.clone(), DataStyle::default());
                            cur_data_name = Some(name);
                        }
                    }
                    Token::End(
                        "number-style" | "currency-style" | "percentage-style" | "date-style"
                        | "time-style",
                    ) => {
                        cur_data_name = None;
                    }
                    Token::Start("number", a) => {
                        if let Some(ds_name) = &cur_data_name
                            && let Some(factor) = attr_local(&a, "display-factor")
                            && is_valid_decimal_lexeme(factor)
                            && let Some(ds) = self.data_styles.get_mut(ds_name)
                        {
                            ds.display_factor = Some(factor.to_owned());
                        }
                    }
                    Token::Start("style", a) => {
                        if let Some(name) = attr_local(&a, "name") {
                            let name = name.to_owned();
                            let family = attr_local(&a, "family").unwrap_or("").to_owned();
                            if let Some(ds_name) = attr_local(&a, "data-style-name") {
                                self.style_to_data.insert(name.clone(), ds_name.to_owned());
                            }
                            cur_style_name = Some(name);
                            cur_family = Some(family);
                        }
                    }
                    Token::End("style") => {
                        cur_style_name = None;
                        cur_family = None;
                    }
                    Token::Start("table-properties", a) => {
                        if let Some(name) = &cur_style_name
                            && cur_family.as_deref() == Some("table")
                            && attr_local(&a, "display") == Some("false")
                        {
                            self.hidden_tables.insert(name.clone(), true);
                        }
                    }
                    Token::Start("table-row-properties", a) => {
                        if let Some(name) = &cur_style_name
                            && cur_family.as_deref() == Some("table-row")
                            && matches!(attr_local(&a, "visibility"), Some("collapse" | "filter"))
                        {
                            self.hidden_rows.insert(name.clone(), true);
                        }
                    }
                    Token::Start("table-column-properties", a) => {
                        if let Some(name) = &cur_style_name
                            && cur_family.as_deref() == Some("table-column")
                            && matches!(attr_local(&a, "visibility"), Some("collapse" | "filter"))
                        {
                            self.hidden_cols.insert(name.clone(), true);
                        }
                    }
                    _ => {}
                }
                Ok(())
            },
            None,
        )
    }
}

fn attr_local<'a>(attrs: &'a Value, local: &str) -> Option<&'a str> {
    if let Some(v) = attrs.get(local).and_then(Value::as_str) {
        return Some(v);
    }
    let suffix = format!("}}{local}");
    let obj = attrs.as_object()?;
    for (k, v) in obj {
        if k.ends_with(&suffix) || k.rsplit_once(':').is_some_and(|(_, r)| r == local) {
            return v.as_str();
        }
    }
    None
}

/// Validates an exact decimal lexeme strictly without passing through `f64`.
pub(crate) fn is_valid_decimal_lexeme(s: &str) -> bool {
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

#[derive(Clone)]
struct PendingCell {
    value_type: Option<String>,
    raw_value: Option<String>,
    string_attr: Option<String>,
    formula: Option<String>,
    style_name: Option<String>,
    text_paras: Vec<String>,
    cur_para: Option<String>,
    repeat: u32,
    col_span: u32,
    row_span: u32,
    covered: bool,
}

impl PendingCell {
    fn from_attrs(a: &Value, covered: bool) -> Result<Self> {
        let repeat = attr_local(a, "number-columns-repeated")
            .map(str::parse::<u32>)
            .transpose()?
            .unwrap_or(1);
        ensure!(repeat > 0, Error::Ambiguous);
        let col_span = attr_local(a, "number-columns-spanned")
            .map(str::parse::<u32>)
            .transpose()?
            .unwrap_or(1)
            .max(1);
        let row_span = attr_local(a, "number-rows-spanned")
            .map(str::parse::<u32>)
            .transpose()?
            .unwrap_or(1)
            .max(1);
        let value_type = attr_local(a, "value-type").map(str::to_owned);
        let raw_value = match value_type.as_deref() {
            Some("date") => attr_local(a, "date-value"),
            Some("time") => attr_local(a, "time-value"),
            Some("boolean") => attr_local(a, "boolean-value"),
            _ => attr_local(a, "value"),
        }
        .map(str::to_owned);
        let string_attr = attr_local(a, "string-value").map(str::to_owned);
        let formula = attr_local(a, "formula").map(str::to_owned);
        let style_name = attr_local(a, "style-name").map(str::to_owned);
        Ok(Self {
            value_type,
            raw_value,
            string_attr,
            formula,
            style_name,
            text_paras: Vec::new(),
            cur_para: None,
            repeat,
            col_span,
            row_span,
            covered,
        })
    }

    fn is_empty(&self) -> bool {
        self.value_type.is_none()
            && self.raw_value.is_none()
            && self.string_attr.is_none()
            && self.formula.is_none()
            && self.text_paras.is_empty()
            && self.col_span == 1
            && self.row_span == 1
            && !self.covered
    }

    fn build_cell(
        &self,
        addr: &str,
        sheet_vis: &str,
        row_hidden: bool,
        col_hidden: bool,
        merge_origin: Option<String>,
    ) -> (Value, Option<String>) {
        let joined_text = if !self.text_paras.is_empty() {
            Some(self.text_paras.join("\n"))
        } else {
            None
        };
        let (kind, cache, str_out) = match self.value_type.as_deref() {
            Some("float" | "currency" | "percentage") => match &self.raw_value {
                Some(v) if is_valid_decimal_lexeme(v) => {
                    ("n", json!({"state": "present", "lexeme": v}), None)
                }
                Some(v) if !v.is_empty() => ("n", json!({"state": "invalid", "lexeme": v}), None),
                _ => ("n", json!({"state": "absent"}), None),
            },
            Some("date" | "time") => match &self.raw_value {
                Some(v) if !v.is_empty() => ("d", json!({"state": "present", "lexeme": v}), None),
                _ => ("d", json!({"state": "absent"}), None),
            },
            Some("boolean") => match self.raw_value.as_deref() {
                Some("true" | "1") => ("b", json!({"state": "present", "lexeme": "1"}), None),
                Some("false" | "0") => ("b", json!({"state": "present", "lexeme": "0"}), None),
                Some(v) if !v.is_empty() => ("b", json!({"state": "invalid", "lexeme": v}), None),
                _ => ("b", json!({"state": "absent"}), None),
            },
            Some("string") => {
                let text = self.string_attr.clone().or(joined_text);
                match text {
                    Some(s) if s.is_empty() => ("str", json!({"state": "empty_string"}), Some(s)),
                    Some(s) => ("str", json!({"state": "present", "lexeme": s}), Some(s)),
                    None => ("str", json!({"state": "absent"}), None),
                }
            }
            Some(other) => match self.raw_value.as_deref().or(joined_text.as_deref()) {
                Some(s) if !s.is_empty() => (
                    other,
                    json!({"state": "present", "lexeme": s}),
                    Some(s.to_owned()),
                ),
                _ => (other, json!({"state": "absent"}), None),
            },
            None => match joined_text {
                Some(s) if !s.is_empty() => {
                    ("str", json!({"state": "present", "lexeme": s}), Some(s))
                }
                Some(_) => ("str", json!({"state": "empty_string"}), None),
                None => ("n", json!({"state": "absent"}), None),
            },
        };
        let formula = self.formula.as_ref().map(|src| {
            json!({
                "source": src,
                "attributes": {"syntax": "openformula"}
            })
        });
        let cell = json!({
            "v": 1,
            "cell": addr,
            "type": kind,
            "style": Value::Null,
            "formula": formula,
            "cache": cache,
            "raw_ref": addr,
            "visibility": {
                "sheet": sheet_vis,
                "row": row_hidden,
                "col": col_hidden,
            },
            "master_cell": Value::Null,
            "master_anchor": Value::Null,
            "sst_index": Value::Null,
            "merge_origin": merge_origin,
        });
        (cell, str_out)
    }
}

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
    // Active merge rectangles: (row_start, row_end, col_start, col_end, origin_addr)
    let mut active_merges: Vec<(u32, u32, u32, u32, String)> = Vec::new();
    let mut sheet_cells_emitted: usize = 0;
    let mut total_merges: usize = 0;
    let _ = prefix;

    walk(
        content_xml,
        |_, tok, _| {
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
                    cur_cell = Some(PendingCell::from_attrs(&a, false)?);
                }
                Token::Start("covered-table-cell", a) if in_row => {
                    cur_cell = Some(PendingCell::from_attrs(&a, true)?);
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
                    if let Some(c) = cur_cell.take() {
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
                    let all_empty = cur_row_cells.iter().all(PendingCell::is_empty);
                    if all_empty {
                        // O(1) RLE skip for empty repeated rows (guards against repeated-bombs).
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
