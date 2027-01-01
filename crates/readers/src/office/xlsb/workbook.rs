//! XLSB workbook metadata, relationships, shared strings, and styles parsing.

use super::super::xlsb_biff12::*;
use super::super::*;
use crate::opc::sst_arena::SstArena;
use crate::xlsx::numfmt::{NumFmtSpec, builtin_numfmt, parse_numfmt};
use std::collections::BTreeMap;
use unidock_model::Error;

const MAX_EXTERN_SHEETS: usize = 65_536;

pub(super) struct SheetMeta {
    pub(super) name: String,
    pub(super) visibility: &'static str,
    pub(super) sheet_id: u32,
    pub(super) rel_id: String,
    pub(super) path: String,
}

pub(super) struct WorkbookMeta {
    pub(super) sheets: Vec<SheetMeta>,
    pub(super) date1904: bool,
    pub(super) extern_sheets: usize,
    pub(super) big_names: Vec<Value>,
    pub(super) sup_books: Vec<Value>,
    pub(super) styles: Vec<NumFmtSpec>,
    pub(super) macro_present: bool,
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

pub(super) fn parse_workbook(pkg: &Package, sst: &mut SstArena<'_>) -> Result<WorkbookMeta> {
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
                ensure!(!name.contains('\0'), Error::Ambiguous);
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
                big_names.push(json!({"offset": rec.offset, "len": rec.len}));
            }
            _ => {}
        }
    }
    ensure!(!sheets.is_empty(), Error::Ambiguous);
    if let Ok(sst_bytes) = pkg.get("xl/sharedStrings.bin") {
        parse_sst(sst_bytes, sst)?;
    }
    let styles = match pkg.get("xl/styles.bin") {
        Ok(st_bytes) => parse_styles(st_bytes)?,
        Err(_) => Vec::new(),
    };
    let macro_present = pkg
        .files
        .keys()
        .any(|k| k.eq_ignore_ascii_case("xl/vbaProject.bin"));
    Ok(WorkbookMeta {
        sheets,
        date1904,
        extern_sheets,
        big_names,
        sup_books,
        styles,
        macro_present,
    })
}
