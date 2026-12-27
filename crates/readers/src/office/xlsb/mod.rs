//! Native streaming XLSB (`BIFF12` / `[MS-XLSB]`) reader over `SstArena`.

mod sheet;
mod workbook;

use super::*;
use crate::opc::sst_arena::SstArena;
use sheet::stream_sheet;
use workbook::parse_workbook;

pub(crate) fn read(pkg: &Package, mut sst: SstArena<'_>, emit: Option<&mut Emit>) -> Result<Value> {
    let wb = parse_workbook(pkg, &mut sst)?;

    let mut locators = Vec::new();
    for (i, s) in wb.sheets.iter().enumerate() {
        locators.push(json!({
            "part": format!("sheet{}", i + 1),
            "format": "xlsb",
            "name": s.name,
            "sheetId": s.sheet_id,
            "id": s.rel_id,
            "path": s.path,
            "visibility": s.visibility,
            "date1904": wb.date1904,
            "ordinal": i,
            "grouped": true,
        }));
    }
    locators[0]["package"] = json!(pkg.inventory);
    let mut catalog = json!({
        "format": "xlsb",
        "inventory": pkg.inventory,
        "sheets": locators,
        "styles": wb.styles.len(),
        "strings": sst.len(),
    });
    if wb.macro_present {
        catalog["macro_present_unexecuted"] = json!(true);
    }
    if wb.extern_sheets > 0 {
        catalog["extern_sheets"] = json!(wb.extern_sheets);
    }
    if !wb.big_names.is_empty() {
        catalog["big_names"] = Value::Array(wb.big_names);
    }
    if !wb.sup_books.is_empty() {
        catalog["sup_books"] = Value::Array(wb.sup_books);
    }
    deliver(catalog, emit, |i, _, blocks| {
        let Ok(sheet_bytes) = pkg.get(&wb.sheets[i].path) else {
            return Ok(Some("missing_sheet"));
        };
        stream_sheet(sheet_bytes, &wb.sheets[i], &sst, &wb.styles, blocks)
    })
}

#[cfg(test)]
mod tests {
    use super::super::xlsb_biff12::*;
    use super::sheet::MergeIndex;
    use super::*;
    use std::collections::BTreeMap;
    use unidock_model::Error;

    fn push_rec(buf: &mut Vec<u8>, id: u16, body: &[u8]) {
        if id < 0x80 {
            buf.push(id as u8);
        } else {
            buf.push(((id & 0x7F) as u8) | 0x80);
            buf.push((id >> 7) as u8);
        }
        let mut n = body.len() as u32;
        loop {
            let mut b = (n & 0x7F) as u8;
            n >>= 7;
            if n != 0 {
                b |= 0x80;
            }
            buf.push(b);
            if n == 0 {
                break;
            }
        }
        buf.extend_from_slice(body);
    }

    #[test]
    fn merge_index_handles_lookup_and_rejects_u32_max_overflow() -> Result<()> {
        let mut idx = MergeIndex::new(vec![(1, 3, 2, 4, "B1".into()), (2, 2, 5, 6, "E2".into())]);
        idx.advance_row(1)?;
        assert_eq!(idx.origin_for(1, 1), None);
        assert_eq!(idx.origin_for(1, 3).as_deref(), Some("B1"));
        idx.advance_row(2)?;
        assert_eq!(idx.origin_for(2, 4).as_deref(), Some("B1"));
        assert_eq!(idx.origin_for(2, 6).as_deref(), Some("E2"));
        idx.advance_row(4)?;
        assert_eq!(idx.origin_for(4, 3), None);

        let mut wb = Vec::new();
        let mut sh = Vec::new();
        sh.extend_from_slice(&0u32.to_le_bytes());
        sh.extend_from_slice(&1u32.to_le_bytes());
        sh.extend_from_slice(&0u32.to_le_bytes());
        let name_u16: Vec<u16> = "S1".encode_utf16().collect();
        sh.extend_from_slice(&(name_u16.len() as u32).to_le_bytes());
        for u in name_u16 {
            sh.extend_from_slice(&u.to_le_bytes());
        }
        push_rec(&mut wb, BRT_BUNDLE_SH, &sh);

        let mut sheet_bytes = Vec::new();
        let mut bad_merge = Vec::new();
        bad_merge.extend_from_slice(&u32::MAX.to_le_bytes());
        bad_merge.extend_from_slice(&u32::MAX.to_le_bytes());
        bad_merge.extend_from_slice(&0u32.to_le_bytes());
        bad_merge.extend_from_slice(&0u32.to_le_bytes());
        push_rec(&mut sheet_bytes, BRT_MERGE_CELL, &bad_merge);

        let mut files = BTreeMap::new();
        files.insert("xl/workbook.bin".to_owned(), wb.as_slice());
        files.insert(
            "xl/worksheets/sheet1.bin".to_owned(),
            sheet_bytes.as_slice(),
        );
        let pkg = Package {
            files,
            inventory: vec![json!({"name": "xl/workbook.bin"})],
        };
        let mut sink = |_ev: Value| Ok(());
        let err = read(&pkg, SstArena::in_memory(1024), Some(&mut sink)).unwrap_err();
        assert_eq!(Error::from_anyhow(&err), Some(Error::Limit));
        Ok(())
    }
}
