//! Streaming XLSB worksheet BIFF12 reader and sweep-line merge index.

use super::super::xlsb_biff12::*;
use super::super::*;
use super::workbook::SheetMeta;
use crate::opc::sst_arena::SstArena;
use crate::xlsx::numfmt::NumFmtSpec;
use unidock_model::{Error, column};

const MAX_MERGES: usize = 100_000;
type MergeSpan = (u32, u32, u32, u32, String);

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

pub(super) struct MergeIndex {
    merges: Vec<MergeSpan>,
    next_idx: usize,
    active: Vec<usize>,
    last_row: u32,
}

impl MergeIndex {
    pub(super) fn new(mut merges: Vec<MergeSpan>) -> Self {
        merges.sort_unstable_by_key(|m| (m.0, m.2, m.1, m.3));
        Self {
            merges,
            next_idx: 0,
            active: Vec::new(),
            last_row: 0,
        }
    }

    pub(super) fn advance_row(&mut self, row: u32) -> Result<()> {
        if row == self.last_row {
            return Ok(());
        }
        ensure!(row > self.last_row, Error::Ambiguous);
        self.last_row = row;
        self.active.retain(|&idx| self.merges[idx].1 >= row);
        let mut added = false;
        while self.next_idx < self.merges.len() && self.merges[self.next_idx].0 <= row {
            if self.merges[self.next_idx].1 >= row {
                self.active.push(self.next_idx);
                added = true;
            }
            self.next_idx += 1;
        }
        if added {
            let merges = &self.merges;
            self.active.sort_unstable_by_key(|&idx| merges[idx].2);
            ensure!(
                self.active
                    .windows(2)
                    .all(|p| merges[p[0]].3 < merges[p[1]].2),
                Error::Ambiguous
            );
        }
        Ok(())
    }

    pub(super) fn origin_for(&self, row: u32, col: u32) -> Option<String> {
        let pos = self.active.partition_point(|&idx| self.merges[idx].3 < col);
        let &idx = self.active.get(pos)?;
        let m = &self.merges[idx];
        (row >= m.0 && row <= m.1 && col >= m.2 && col <= m.3).then(|| m.4.clone())
    }
}

fn collect_col_and_merges(bytes: &[u8]) -> Result<(Vec<bool>, Vec<MergeSpan>)> {
    let mut col_hidden = vec![false; 16385];
    let mut merges = Vec::new();
    let mut r1 = Biff12Reader::new(bytes);
    while let Some(rec) = r1.next_record()? {
        match rec.id {
            BRT_COL_INFO if rec.body.len() >= 18 => {
                let c1 = read_u32(rec.body, 0)?
                    .checked_add(1)
                    .ok_or_else(|| anyhow::anyhow!(Error::Limit))?
                    as usize;
                let c2 = read_u32(rec.body, 4)?
                    .checked_add(1)
                    .ok_or_else(|| anyhow::anyhow!(Error::Limit))?
                    as usize;
                let flags = u16::from_le_bytes([rec.body[16], rec.body[17]]);
                let hidden = (flags & 1) != 0;
                if c1 >= 1 && c1 <= c2 && c2 <= 16384 {
                    col_hidden[c1..=c2].fill(hidden);
                }
            }
            BRT_MERGE_CELL if rec.body.len() >= 16 => {
                ensure!(merges.len() < MAX_MERGES, Error::Limit);
                let r1_idx = read_u32(rec.body, 0)?
                    .checked_add(1)
                    .ok_or_else(|| anyhow::anyhow!(Error::Limit))?;
                let r2_idx = read_u32(rec.body, 4)?
                    .checked_add(1)
                    .ok_or_else(|| anyhow::anyhow!(Error::Limit))?;
                let c1_idx = read_u32(rec.body, 8)?
                    .checked_add(1)
                    .ok_or_else(|| anyhow::anyhow!(Error::Limit))?;
                let c2_idx = read_u32(rec.body, 12)?
                    .checked_add(1)
                    .ok_or_else(|| anyhow::anyhow!(Error::Limit))?;
                ensure!(
                    r1_idx <= r2_idx && r2_idx <= 1_048_576 && c1_idx <= c2_idx && c2_idx <= 16_384,
                    Error::Limit
                );
                let origin = format!("{}{}", column(c1_idx)?, r1_idx);
                merges.push((r1_idx, r2_idx, c1_idx, c2_idx, origin));
            }
            _ => {}
        }
    }
    Ok((col_hidden, merges))
}

fn flush_row(
    row_no: u32,
    hidden: bool,
    cells: &mut serde_json::Map<String, Value>,
    raw: &mut serde_json::Map<String, Value>,
    strings: &mut serde_json::Map<String, Value>,
    num_src: &mut serde_json::Map<String, Value>,
    blocks: &mut crate::dispatch::Blocks<'_>,
) -> Result<()> {
    if cells.is_empty() {
        return Ok(());
    }
    let mut obj = json!({
        "row": row_no,
        "hidden": hidden,
        "cells": std::mem::take(cells),
        "raw": std::mem::take(raw),
        "strings": std::mem::take(strings),
    });
    if !num_src.is_empty() {
        obj["numeric_source"] = Value::Object(std::mem::take(num_src));
    }
    blocks.push(obj)
}

#[allow(clippy::too_many_arguments)]
fn decode_cell_record(
    norm: u16,
    body: &[u8],
    addr: &str,
    xf: usize,
    sst: &SstArena<'_>,
    styles: &[NumFmtSpec],
    strings_map: &mut serde_json::Map<String, Value>,
    numeric_src_map: &mut serde_json::Map<String, Value>,
) -> Result<(&'static str, Value, Value, Option<usize>)> {
    let mut sst_idx = None;
    let mut formula = Value::Null;
    let (kind, cache) = match norm {
        BRT_CELL_BLANK => ("blank", json!({"state": "absent"})),
        BRT_CELL_RK => {
            let rk = read_u32(body, 8)?;
            let (lex, is_f64) = decode_rk(rk)?;
            if is_f64 {
                numeric_src_map.insert(addr.to_owned(), json!("binary_f64"));
            }
            let k = if is_date_style(styles, xf) { "d" } else { "n" };
            (k, json!({"state": "present", "lexeme": lex}))
        }
        BRT_CELL_REAL => {
            let v = read_f64(body, 8)?;
            numeric_src_map.insert(addr.to_owned(), json!("binary_f64"));
            let k = if is_date_style(styles, xf) { "d" } else { "n" };
            (k, json!({"state": "present", "lexeme": v.to_string()}))
        }
        BRT_CELL_BOOL => {
            let v = *body.get(8).context(Error::Ambiguous)?;
            ensure!(v <= 1, Error::Ambiguous);
            ("b", json!({"state": "present", "lexeme": v.to_string()}))
        }
        BRT_CELL_ERROR => {
            let code = *body.get(8).context(Error::Ambiguous)?;
            (
                "e",
                json!({"state": "error", "lexeme": error_code_name(code)?}),
            )
        }
        BRT_CELL_ST | BRT_CELL_RSTRING => {
            let off = if norm == BRT_CELL_ST { 8 } else { 9 };
            let (s, _) = read_xl_wide_string(body, off)?;
            if s.is_empty() {
                ("str", json!({"state": "empty_string"}))
            } else {
                strings_map.insert(addr.to_owned(), json!(s));
                ("str", json!({"state": "present", "lexeme": s}))
            }
        }
        BRT_CELL_ISST => {
            let idx = read_u32(body, 8)? as usize;
            let s = sst.get_cow(idx)?;
            sst_idx = Some(idx);
            if s.is_empty() {
                ("s", json!({"state": "empty_string"}))
            } else {
                strings_map.insert(addr.to_owned(), json!(s.as_ref()));
                ("s", json!({"state": "present", "lexeme": s.as_ref()}))
            }
        }
        BRT_FMLA_STRING => {
            let (s, next) = read_xl_wide_string(body, 8)?;
            let tokens = body.get(next + 6..).unwrap_or(&[]);
            formula = json!({"source": "", "attributes": {"syntax": "biff12", "tokens": hex::encode(tokens)}});
            if s.is_empty() {
                ("str", json!({"state": "empty_string"}))
            } else {
                strings_map.insert(addr.to_owned(), json!(s));
                ("str", json!({"state": "present", "lexeme": s}))
            }
        }
        BRT_FMLA_NUM => {
            let v = read_f64(body, 8)?;
            numeric_src_map.insert(addr.to_owned(), json!("binary_f64"));
            let tokens = body.get(22..).unwrap_or(&[]);
            formula = json!({"source": "", "attributes": {"syntax": "biff12", "tokens": hex::encode(tokens)}});
            let k = if is_date_style(styles, xf) { "d" } else { "n" };
            (k, json!({"state": "present", "lexeme": v.to_string()}))
        }
        BRT_FMLA_BOOL => {
            let v = *body.get(8).context(Error::Ambiguous)?;
            ensure!(v <= 1, Error::Ambiguous);
            let tokens = body.get(15..).unwrap_or(&[]);
            formula = json!({"source": "", "attributes": {"syntax": "biff12", "tokens": hex::encode(tokens)}});
            ("b", json!({"state": "present", "lexeme": v.to_string()}))
        }
        BRT_FMLA_ERROR => {
            let code = *body.get(8).context(Error::Ambiguous)?;
            let tokens = body.get(15..).unwrap_or(&[]);
            formula = json!({"source": "", "attributes": {"syntax": "biff12", "tokens": hex::encode(tokens)}});
            (
                "e",
                json!({"state": "error", "lexeme": error_code_name(code)?}),
            )
        }
        _ => unreachable!(),
    };
    Ok((kind, cache, formula, sst_idx))
}

pub(super) fn stream_sheet(
    bytes: &[u8],
    sheet: &SheetMeta,
    sst: &SstArena<'_>,
    styles: &[NumFmtSpec],
    blocks: &mut crate::dispatch::Blocks<'_>,
) -> Result<Option<&'static str>> {
    let (col_hidden, merges) = collect_col_and_merges(bytes)?;
    let mut merge_index = MergeIndex::new(merges);

    let mut r2 = Biff12Reader::new(bytes);
    let mut in_sheet_data = false;
    let mut cur_row: Option<u32> = None;
    let mut cur_row_hidden = false;
    let mut cells_map = serde_json::Map::new();
    let mut raw_map = serde_json::Map::new();
    let mut strings_map = serde_json::Map::new();
    let mut numeric_src_map = serde_json::Map::new();

    while let Some(rec) = r2.next_record()? {
        match rec.id {
            BRT_BEGIN_SHEET_DATA => in_sheet_data = true,
            BRT_END_SHEET_DATA => {
                if let Some(rn) = cur_row.take() {
                    flush_row(
                        rn,
                        cur_row_hidden,
                        &mut cells_map,
                        &mut raw_map,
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
                            &mut raw_map,
                            &mut strings_map,
                            &mut numeric_src_map,
                            blocks,
                        )?;
                    }
                    ensure!(rec.body.len() >= 4, Error::Ambiguous);
                    let rw = read_u32(rec.body, 0)?;
                    ensure!(rw < 1_048_576, Error::Limit);
                    let next_row = rw + 1;
                    merge_index.advance_row(next_row)?;
                    cur_row = Some(next_row);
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
                    let origin = merge_index.origin_for(row_no, col1);
                    let (kind, cache, formula, sst_idx) = decode_cell_record(
                        norm,
                        rec.body,
                        &addr,
                        xf,
                        sst,
                        styles,
                        &mut strings_map,
                        &mut numeric_src_map,
                    )?;
                    let raw_bytes = bytes.get(rec.offset..rec.end).context(Error::Ambiguous)?;
                    ensure!(!raw_bytes.is_empty(), Error::Ambiguous);
                    raw_map.insert(addr.clone(), json!(hex::encode(raw_bytes)));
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
