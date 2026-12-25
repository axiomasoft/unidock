//! Native streaming XLSB (`BIFF12` / `[MS-XLSB]`) reader over `SstArena`.

use super::xlsb_biff12::*;
use super::*;
use crate::opc::sst_arena::SstArena;
use crate::xlsx::numfmt::{NumFmtSpec, builtin_numfmt, parse_numfmt};
use std::collections::BTreeMap;
use unidock_model::{Error, column};

const MAX_EXTERN_SHEETS: usize = 65_536;
const MAX_MERGES: usize = 100_000;

struct SheetMeta {
    name: String,
    visibility: &'static str,
    sheet_id: u32,
    rel_id: String,
    path: String,
}

fn parse_wb_rels(pkg: &Package) -> Result<BTreeMap<String, String>> {
    let mut map = BTreeMap::new();
    let Ok(rels_xml) = pkg.get("xl/_rels/workbook.bin.rels") else {
        return Ok(map);
    };
    walk(
        rels_xml,
        |_, tok, _| {
            if let Token::Start("Relationship", a) = tok
                && let (Some(id), Some(target)) = (a["Id"].as_str(), a["Target"].as_str())
            {
                let norm = target
                    .strip_prefix('/')
                    .map(str::to_owned)
                    .unwrap_or_else(|| format!("xl/{target}"));
                map.insert(id.to_owned(), norm);
            }
            Ok(())
        },
        None,
    )?;
    Ok(map)
}

fn parse_sst(bytes: &[u8], arena: &mut SstArena<'_>) -> Result<()> {
    let mut reader = Biff12Reader::new(bytes);
    while let Some(rec) = reader.next_record()? {
        match rec.id {
            BRT_BEGIN_SST => {}
            BRT_SST_ITEM => {
                ensure!(rec.body.len() >= 5, Error::Ambiguous);
                let (s, _) = read_xl_wide_string(rec.body, 1)?;
                arena.push(&s)?;
            }
            _ => {}
        }
    }
    Ok(())
}

fn parse_styles(bytes: &[u8]) -> Result<Vec<NumFmtSpec>> {
    let mut fmts: BTreeMap<u32, NumFmtSpec> = BTreeMap::new();
    let mut xfs = Vec::new();
    let mut in_cell_xfs = false;
    let mut reader = Biff12Reader::new(bytes);
    while let Some(rec) = reader.next_record()? {
        match rec.id {
            BRT_FMT => {
                let id =
                    u16::from_le_bytes(rec.body.get(0..2).context(Error::Ambiguous)?.try_into()?)
                        as u32;
                let (code, _) = read_xl_wide_string(rec.body, 2)?;
                if let Ok(spec) = parse_numfmt(id, &code) {
                    fmts.insert(id, spec);
                }
            }
            BRT_BEGIN_CELL_XFS => in_cell_xfs = true,
            BRT_END_CELL_XFS => in_cell_xfs = false,
            BRT_XF if in_cell_xfs => {
                let nf_id =
                    u16::from_le_bytes(rec.body.get(2..4).context(Error::Ambiguous)?.try_into()?)
                        as u32;
                let spec = fmts
                    .get(&nf_id)
                    .cloned()
                    .or_else(|| builtin_numfmt(nf_id))
                    .unwrap_or(NumFmtSpec {
                        id: nf_id,
                        code: "General".into(),
                        kind: crate::xlsx::numfmt::NumFmtKind::General,
                        sections: 1,
                    });
                xfs.push(spec);
            }
            _ => {}
        }
    }
    Ok(xfs)
}

fn is_date_style(styles: &[NumFmtSpec], xf: usize) -> bool {
    styles.get(xf).is_some_and(NumFmtSpec::is_date_or_time)
}

#[allow(clippy::too_many_arguments)]
fn build_cell(
    addr: &str,
    kind: &str,
    style: usize,
    cache: Value,
    formula: Value,
    sheet_vis: &str,
    row_hidden: bool,
    col_hidden: bool,
    sst_index: Option<usize>,
    merge_origin: Option<String>,
) -> Value {
    json!({
        "v": 1,
        "cell": addr,
        "type": kind,
        "style": style,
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
        "sst_index": sst_index,
        "merge_origin": merge_origin,
    })
}

fn stream_sheet(
    bytes: &[u8],
    sheet: &SheetMeta,
    sst: &SstArena<'_>,
    styles: &[NumFmtSpec],
    blocks: &mut crate::dispatch::Blocks<'_>,
) -> Result<Option<&'static str>> {
    let mut col_hidden = [false; 16385];
    let mut merges: Vec<(u32, u32, u32, u32, String)> = Vec::new();
    // Pass 1: collect merges (may appear after sheetData) and col info.
    {
        let mut r1 = Biff12Reader::new(bytes);
        while let Some(rec) = r1.next_record()? {
            match rec.id {
                BRT_COL_INFO if rec.body.len() >= 18 => {
                    let c1 = read_u32(rec.body, 0)? as usize + 1;
                    let c2 = read_u32(rec.body, 4)? as usize + 1;
                    let flags = u16::from_le_bytes([rec.body[16], rec.body[17]]);
                    let hidden = (flags & 1) != 0;
                    if c1 >= 1 && c1 <= c2 && c2 <= 16384 {
                        col_hidden[c1..=c2].fill(hidden);
                    }
                }
                BRT_MERGE_CELL if rec.body.len() >= 16 => {
                    ensure!(merges.len() < MAX_MERGES, Error::Limit);
                    let r1_idx = read_u32(rec.body, 0)? + 1;
                    let r2_idx = read_u32(rec.body, 4)? + 1;
                    let c1_idx = read_u32(rec.body, 8)? + 1;
                    let c2_idx = read_u32(rec.body, 12)? + 1;
                    let origin = format!("{}{}", column(c1_idx)?, r1_idx);
                    merges.push((r1_idx, r2_idx, c1_idx, c2_idx, origin));
                }
                _ => {}
            }
        }
    }
    let merge_origin_for = |r: u32, c: u32| -> Option<String> {
        merges
            .iter()
            .find(|m| r >= m.0 && r <= m.1 && c >= m.2 && c <= m.3)
            .map(|m| m.4.clone())
    };

    let mut r2 = Biff12Reader::new(bytes);
    let mut in_sheet_data = false;
    let mut cur_row: Option<u32> = None;
    let mut cur_row_hidden = false;
    let mut cells_map = serde_json::Map::new();
    let mut strings_map = serde_json::Map::new();
    let mut numeric_src_map = serde_json::Map::new();

    let flush_row = |row_no: u32,
                     hidden: bool,
                     cells: &mut serde_json::Map<String, Value>,
                     strings: &mut serde_json::Map<String, Value>,
                     num_src: &mut serde_json::Map<String, Value>,
                     blocks: &mut crate::dispatch::Blocks<'_>|
     -> Result<()> {
        if cells.is_empty() {
            return Ok(());
        }
        let mut obj = json!({
            "row": row_no,
            "hidden": hidden,
            "cells": std::mem::take(cells),
            "strings": std::mem::take(strings),
        });
        if !num_src.is_empty() {
            obj["numeric_source"] = Value::Object(std::mem::take(num_src));
        }
        blocks.push(obj)
    };

    while let Some(rec) = r2.next_record()? {
        match rec.id {
            BRT_BEGIN_SHEET_DATA => in_sheet_data = true,
            BRT_END_SHEET_DATA => {
                if let Some(rn) = cur_row.take() {
                    flush_row(
                        rn,
                        cur_row_hidden,
                        &mut cells_map,
                        &mut strings_map,
                        &mut numeric_src_map,
                        blocks,
                    )?;
                }
                in_sheet_data = false;
            }
            id if in_sheet_data => {
                let norm = if (0x000C..=0x0012).contains(&id) {
                    id - 0x000B
                } else {
                    id
                };
                if norm == BRT_ROW_HDR {
                    if let Some(rn) = cur_row.take() {
                        flush_row(
                            rn,
                            cur_row_hidden,
                            &mut cells_map,
                            &mut strings_map,
                            &mut numeric_src_map,
                            blocks,
                        )?;
                    }
                    ensure!(rec.body.len() >= 4, Error::Ambiguous);
                    let rw = read_u32(rec.body, 0)?;
                    ensure!(rw < 1_048_576, Error::Limit);
                    cur_row = Some(rw + 1);
                    // `[MS-XLSB] §2.4.749` BrtRowHdr: byte 11 bit 0x10 is fDyZero (hidden).
                    cur_row_hidden = rec.body.get(11).is_some_and(|b| (b & 0x10) != 0);
                } else if let Some(row_no) = cur_row {
                    if !matches!(
                        norm,
                        BRT_CELL_BLANK
                            | BRT_CELL_RK
                            | BRT_CELL_ERROR
                            | BRT_CELL_BOOL
                            | BRT_CELL_REAL
                            | BRT_CELL_ST
                            | BRT_CELL_ISST
                            | BRT_FMLA_STRING
                            | BRT_FMLA_NUM
                            | BRT_FMLA_BOOL
                            | BRT_FMLA_ERROR
                            | BRT_CELL_RSTRING
                    ) {
                        continue;
                    }
                    ensure!(rec.body.len() >= 8, Error::Ambiguous);
                    let col0 = read_u32(rec.body, 0)?;
                    ensure!(col0 < 16_384, Error::Limit);
                    let col1 = col0 + 1;
                    let xf = (read_u32(rec.body, 4)? & 0x00FF_FFFF) as usize;
                    let addr = format!("{}{}", column(col1)?, row_no);
                    let chidden = col_hidden[col1 as usize];
                    let origin = merge_origin_for(row_no, col1);
                    let mut sst_idx = None;
                    let mut formula = Value::Null;
                    let (kind, cache) = match norm {
                        BRT_CELL_BLANK => ("blank", json!({"state": "absent"})),
                        BRT_CELL_RK => {
                            let rk = read_u32(rec.body, 8)?;
                            let (lex, is_f64) = decode_rk(rk)?;
                            if is_f64 {
                                numeric_src_map.insert(addr.clone(), json!("binary_f64"));
                            }
                            let k = if is_date_style(styles, xf) { "d" } else { "n" };
                            (k, json!({"state": "present", "lexeme": lex}))
                        }
                        BRT_CELL_REAL => {
                            let v = read_f64(rec.body, 8)?;
                            numeric_src_map.insert(addr.clone(), json!("binary_f64"));
                            let k = if is_date_style(styles, xf) { "d" } else { "n" };
                            (k, json!({"state": "present", "lexeme": v.to_string()}))
                        }
                        BRT_CELL_BOOL => {
                            let v = *rec.body.get(8).context(Error::Ambiguous)?;
                            ensure!(v <= 1, Error::Ambiguous);
                            ("b", json!({"state": "present", "lexeme": v.to_string()}))
                        }
                        BRT_CELL_ERROR => {
                            let code = *rec.body.get(8).context(Error::Ambiguous)?;
                            (
                                "e",
                                json!({"state": "error", "lexeme": error_code_name(code)?}),
                            )
                        }
                        BRT_CELL_ST => {
                            let (s, _) = read_xl_wide_string(rec.body, 8)?;
                            if s.is_empty() {
                                ("str", json!({"state": "empty_string"}))
                            } else {
                                strings_map.insert(addr.clone(), json!(s));
                                ("str", json!({"state": "present", "lexeme": s}))
                            }
                        }
                        BRT_CELL_RSTRING => {
                            let (s, _) = read_xl_wide_string(rec.body, 9)?;
                            if s.is_empty() {
                                ("str", json!({"state": "empty_string"}))
                            } else {
                                strings_map.insert(addr.clone(), json!(s));
                                ("str", json!({"state": "present", "lexeme": s}))
                            }
                        }
                        BRT_CELL_ISST => {
                            let idx = read_u32(rec.body, 8)? as usize;
                            let s = sst.get_cow(idx)?;
                            sst_idx = Some(idx);
                            if s.is_empty() {
                                ("s", json!({"state": "empty_string"}))
                            } else {
                                strings_map.insert(addr.clone(), json!(s.as_ref()));
                                ("s", json!({"state": "present", "lexeme": s.as_ref()}))
                            }
                        }
                        BRT_FMLA_STRING => {
                            let (s, next) = read_xl_wide_string(rec.body, 8)?;
                            let tokens = rec.body.get(next + 6..).unwrap_or(&[]);
                            formula = json!({"source": "", "attributes": {"syntax": "biff12", "tokens": hex::encode(tokens)}});
                            if s.is_empty() {
                                ("str", json!({"state": "empty_string"}))
                            } else {
                                strings_map.insert(addr.clone(), json!(s));
                                ("str", json!({"state": "present", "lexeme": s}))
                            }
                        }
                        BRT_FMLA_NUM => {
                            let v = read_f64(rec.body, 8)?;
                            numeric_src_map.insert(addr.clone(), json!("binary_f64"));
                            let tokens = rec.body.get(22..).unwrap_or(&[]);
                            formula = json!({"source": "", "attributes": {"syntax": "biff12", "tokens": hex::encode(tokens)}});
                            let k = if is_date_style(styles, xf) { "d" } else { "n" };
                            (k, json!({"state": "present", "lexeme": v.to_string()}))
                        }
                        BRT_FMLA_BOOL => {
                            let v = *rec.body.get(8).context(Error::Ambiguous)?;
                            ensure!(v <= 1, Error::Ambiguous);
                            let tokens = rec.body.get(15..).unwrap_or(&[]);
                            formula = json!({"source": "", "attributes": {"syntax": "biff12", "tokens": hex::encode(tokens)}});
                            ("b", json!({"state": "present", "lexeme": v.to_string()}))
                        }
                        BRT_FMLA_ERROR => {
                            let code = *rec.body.get(8).context(Error::Ambiguous)?;
                            let tokens = rec.body.get(15..).unwrap_or(&[]);
                            formula = json!({"source": "", "attributes": {"syntax": "biff12", "tokens": hex::encode(tokens)}});
                            (
                                "e",
                                json!({"state": "error", "lexeme": error_code_name(code)?}),
                            )
                        }
                        _ => unreachable!(),
                    };
                    cells_map.insert(
                        addr.clone(),
                        build_cell(
                            &addr,
                            kind,
                            xf,
                            cache,
                            formula,
                            sheet.visibility,
                            cur_row_hidden,
                            chidden,
                            sst_idx,
                            origin,
                        ),
                    );
                }
            }
            _ => {}
        }
    }
    Ok(None)
}

pub(crate) fn read(pkg: &Package, mut sst: SstArena<'_>, emit: Option<&mut Emit>) -> Result<Value> {
    let wb_bytes = pkg.get("xl/workbook.bin")?;
    let rels = parse_wb_rels(pkg)?;
    let mut sheets = Vec::new();
    let mut date1904 = false;
    let mut extern_sheets = 0usize;
    let mut big_names = Vec::new();
    let mut sup_books = Vec::new();

    let mut r = Biff12Reader::new(wb_bytes);
    while let Some(rec) = r.next_record()? {
        match rec.id {
            BRT_WB_PROP if rec.body.len() >= 4 => {
                date1904 = (rec.body[0] & 0x01) != 0;
            }
            BRT_BUNDLE_SH if rec.body.len() >= 12 => {
                let hs_state = read_u32(rec.body, 0)?;
                let visibility = match hs_state {
                    0 => "visible",
                    1 => "hidden",
                    2 => "veryHidden",
                    _ => bail!(Error::Ambiguous),
                };
                let sheet_id = read_u32(rec.body, 4)?;
                let (rel_id_opt, next) = read_xl_nullable_wide_string(rec.body, 8)?;
                let rel_id = rel_id_opt.unwrap_or_default();
                let (name, _) = read_xl_wide_string(rec.body, next)?;
                let path = rels
                    .get(&rel_id)
                    .cloned()
                    .unwrap_or_else(|| format!("xl/worksheets/sheet{sheet_id}.bin"));
                sheets.push(SheetMeta {
                    name,
                    visibility,
                    sheet_id,
                    rel_id,
                    path,
                });
            }
            BRT_EXTERN_SHEET if rec.body.len() >= 4 => {
                let count = read_u32(rec.body, 0)? as usize;
                ensure!(count <= MAX_EXTERN_SHEETS, Error::Limit);
                extern_sheets += count;
            }
            BRT_SUP_BOOK_SRC if !rec.body.is_empty() => {
                sup_books.push(json!({"offset": rec.offset, "len": rec.len}));
            }
            BRT_BIG_NAME => {
                // Safe header-only registration (payload never allocated/loaded).
                big_names.push(json!({"offset": rec.offset, "len": rec.len}));
            }
            _ => {}
        }
    }
    ensure!(!sheets.is_empty(), Error::Ambiguous);
    if let Ok(sst_bytes) = pkg.get("xl/sharedStrings.bin") {
        parse_sst(sst_bytes, &mut sst)?;
    }
    let styles = match pkg.get("xl/styles.bin") {
        Ok(st_bytes) => parse_styles(st_bytes)?,
        Err(_) => Vec::new(),
    };
    let macro_present = pkg
        .files
        .keys()
        .any(|k| k.eq_ignore_ascii_case("xl/vbaProject.bin"));

    let mut locators = Vec::new();
    for (i, s) in sheets.iter().enumerate() {
        locators.push(json!({
            "part": format!("sheet{}", i + 1),
            "format": "xlsb",
            "name": s.name,
            "sheetId": s.sheet_id,
            "id": s.rel_id,
            "path": s.path,
            "visibility": s.visibility,
            "date1904": date1904,
            "ordinal": i,
            "grouped": true,
        }));
    }
    locators[0]["package"] = json!(pkg.inventory);
    let mut catalog = json!({
        "format": "xlsb",
        "inventory": pkg.inventory,
        "sheets": locators,
        "styles": styles.len(),
        "strings": sst.len(),
    });
    if macro_present {
        catalog["macro_present_unexecuted"] = json!(true);
    }
    if extern_sheets > 0 {
        catalog["extern_sheets"] = json!(extern_sheets);
    }
    if !big_names.is_empty() {
        catalog["big_names"] = Value::Array(big_names);
    }
    if !sup_books.is_empty() {
        catalog["sup_books"] = Value::Array(sup_books);
    }
    deliver(catalog, emit, |i, _, blocks| {
        let Ok(sheet_bytes) = pkg.get(&sheets[i].path) else {
            return Ok(Some("missing_sheet"));
        };
        stream_sheet(sheet_bytes, &sheets[i], &sst, &styles, blocks)
    })
}
