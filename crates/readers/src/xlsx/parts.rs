//! Streaming extractors for supplementary OOXML parts without external dereferencing.
#![cfg_attr(not(feature = "office"), allow(dead_code))]

use crate::markup::{Token, walk};
use anyhow::{Result, ensure};
use serde_json::{Value, json};
use unidock_model::Error;

const MAX_RECORDS: usize = 50_000;

fn push_bounded(out: &mut Vec<Value>, item: Value) -> Result<()> {
    ensure!(out.len() < MAX_RECORDS, Error::Limit);
    out.push(item);
    Ok(())
}

/// Extracts external link targets (from optional `.rels`) and cached sheet values.
pub fn parse_external_link(xml: &[u8], rels_xml: Option<&[u8]>, path: &str) -> Result<Vec<Value>> {
    let mut out = Vec::new();
    if let Some(rels) = rels_xml {
        walk(
            rels,
            |_, tok, _| {
                if let Token::Start("Relationship", a) = tok {
                    push_bounded(
                        &mut out,
                        json!({
                            "kind": "external_link_target",
                            "path": path,
                            "id": a["Id"],
                            "target": a["Target"],
                            "target_mode": a["TargetMode"],
                        }),
                    )?;
                }
                Ok(())
            },
            None,
        )?;
    }
    let mut sheet_names: Vec<String> = Vec::new();
    let mut cur_sheet: Option<usize> = None;
    let mut cur_cell: Option<String> = None;
    let mut in_val = false;
    let mut buf = String::new();
    walk(
        xml,
        |_, tok, _| {
            match tok {
                Token::Start("sheetName", a) => {
                    if let Some(val) = a["val"].as_str() {
                        sheet_names.push(val.to_owned());
                    }
                }
                Token::Start("sheetData", a) => {
                    cur_sheet = a["sheetId"].as_str().and_then(|s| s.parse::<usize>().ok());
                }
                Token::End("sheetData") => cur_sheet = None,
                Token::Start("cell", a) => {
                    cur_cell = a["r"].as_str().map(str::to_owned);
                }
                Token::End("cell") => cur_cell = None,
                Token::Start("v", _) if cur_cell.is_some() => {
                    in_val = true;
                    buf.clear();
                }
                Token::Text(s) if in_val => buf.push_str(&s),
                Token::End("v") if in_val => {
                    in_val = false;
                    let sname = cur_sheet
                        .and_then(|id| sheet_names.get(id))
                        .cloned()
                        .unwrap_or_default();
                    push_bounded(
                        &mut out,
                        json!({
                            "kind": "external_link_cache",
                            "path": path,
                            "sheet_id": cur_sheet,
                            "sheet_name": sname,
                            "cell": cur_cell,
                            "lexeme": buf,
                        }),
                    )?;
                }
                _ => {}
            }
            Ok(())
        },
        None,
    )?;
    Ok(out)
}

/// Extracts Excel 365 threaded comments (`xl/threadedComments/*.xml`).
pub fn parse_threaded_comments(xml: &[u8], path: &str) -> Result<Vec<Value>> {
    let mut out = Vec::new();
    let mut current: Option<Value> = None;
    let mut in_text = false;
    let mut buf = String::new();
    walk(
        xml,
        |_, tok, _| {
            match tok {
                Token::Start("threadedComment", a) => {
                    buf.clear();
                    current = Some(json!({
                        "kind": "threaded_comment",
                        "path": path,
                        "ref": a["ref"],
                        "id": a["id"],
                        "parent_id": a["parentId"],
                        "person_id": a["personId"],
                        "timestamp": a["dT"],
                        "done": a["done"],
                    }));
                }
                Token::Start("text", _) if current.is_some() => in_text = true,
                Token::Text(s) if in_text => buf.push_str(&s),
                Token::End("text") => in_text = false,
                Token::End("threadedComment") => {
                    if let Some(mut rec) = current.take() {
                        rec["text"] = json!(buf);
                        push_bounded(&mut out, rec)?;
                    }
                }
                _ => {}
            }
            Ok(())
        },
        None,
    )?;
    Ok(out)
}

/// Extracts PivotCache source metadata and field definitions (`xl/pivotCache/*.xml`).
pub fn parse_pivot_cache(xml: &[u8], path: &str) -> Result<Vec<Value>> {
    let mut out = Vec::new();
    let mut record_count = 0usize;
    walk(
        xml,
        |_, tok, _| {
            match tok {
                Token::Start("worksheetSource", a) => {
                    push_bounded(
                        &mut out,
                        json!({
                            "kind": "pivot_source",
                            "path": path,
                            "sheet": a["sheet"],
                            "ref": a["ref"],
                            "name": a["name"],
                        }),
                    )?;
                }
                Token::Start("cacheField", a) => {
                    push_bounded(
                        &mut out,
                        json!({
                            "kind": "pivot_field",
                            "path": path,
                            "name": a["name"],
                            "num_fmt_id": a["numFmtId"],
                        }),
                    )?;
                }
                Token::Start("r", _) => {
                    record_count += 1;
                }
                _ => {}
            }
            Ok(())
        },
        None,
    )?;
    if record_count > 0 {
        push_bounded(
            &mut out,
            json!({
                "kind": "pivot_records_summary",
                "path": path,
                "record_count": record_count,
            }),
        )?;
    }
    Ok(out)
}

/// Extracts chart text labels and series formula references (`xl/charts/*.xml`).
pub fn parse_chart_labels(xml: &[u8], path: &str) -> Result<Vec<Value>> {
    let mut out = Vec::new();
    let mut in_str_cache = false;
    let mut in_tx = false;
    let mut capture: Option<&'static str> = None;
    let mut buf = String::new();
    walk(
        xml,
        |_, tok, _| {
            match tok {
                Token::Start("strCache", _) => in_str_cache = true,
                Token::End("strCache") => in_str_cache = false,
                Token::Start("tx", _) => in_tx = true,
                Token::End("tx") => in_tx = false,
                Token::Start("t", _) => {
                    capture = Some("chart_label");
                    buf.clear();
                }
                Token::Start("f", _) => {
                    capture = Some("chart_formula");
                    buf.clear();
                }
                Token::Start("v", _) if in_str_cache || in_tx => {
                    capture = Some("chart_label");
                    buf.clear();
                }
                Token::Text(s) if capture.is_some() => buf.push_str(&s),
                Token::End("t" | "f" | "v") if capture.is_some() => {
                    if let Some(kind) = capture.take()
                        && !buf.is_empty()
                    {
                        push_bounded(
                            &mut out,
                            json!({
                                "kind": kind,
                                "path": path,
                                "text": buf,
                            }),
                        )?;
                    }
                }
                _ => {}
            }
            Ok(())
        },
        None,
    )?;
    Ok(out)
}
