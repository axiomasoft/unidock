use crate::{archive::Package, markup::*};
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use unidock_model::Error;

pub fn field<'a>(a: &'a Value, k: &str) -> Result<&'a str> {
    a[k].as_str().context(Error::Ambiguous)
}

fn relationships(data: &[u8]) -> Result<BTreeMap<String, (String, String)>> {
    let mut rels = BTreeMap::new();
    scan(
        data,
        "http://schemas.openxmlformats.org/package/2006/relationships",
        "Relationships",
        |t, _| {
            if let Token::Start("Relationship", a) = t {
                let path = field(&a, "Target")?;
                let ty = field(&a, "Type")?;
                let kind = ty
                    .strip_prefix(
                        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/",
                    )
                    .unwrap_or(ty);
                ensure!(
                    a["TargetMode"].as_str().is_none_or(|m| m == "Internal")
                        && !path.contains([':', '%', '\\'])
                        && !path.split('/').any(|p| p == "."),
                    Error::Ambiguous
                );
                ensure!(
                    rels.insert(
                        field(&a, "Id")?.to_owned(),
                        (kind.to_owned(), path.to_owned())
                    )
                    .is_none(),
                    Error::Ambiguous
                );
            }
            Ok(())
        },
    )?;
    Ok(rels)
}
pub fn main_part(pkg: &Package) -> Result<(String, BTreeMap<String, String>)> {
    ensure!(
        pkg.files.contains_key("[Content_Types].xml"),
        Error::RequiresExpansion
    );
    let mut types = BTreeMap::new();
    scan(
        pkg.get("[Content_Types].xml")?,
        "http://schemas.openxmlformats.org/package/2006/content-types",
        "Types",
        |t, _| {
            if let Token::Start("Override", a) = t {
                ensure!(
                    types
                        .insert(
                            field(&a, "PartName")?.to_owned(),
                            field(&a, "ContentType")?.to_owned()
                        )
                        .is_none(),
                    Error::Ambiguous
                );
            }
            Ok(())
        },
    )?;
    let rels = relationships(pkg.get("_rels/.rels")?)?;
    let mut paths = rels
        .values()
        .filter(|(k, _)| k == "officeDocument")
        .map(|(_, v)| v.trim_start_matches('/'));
    let path = paths.next().context(Error::Ambiguous)?;
    ensure!(
        paths.next().is_none() && !path.split('/').any(|p| p == ".."),
        Error::Ambiguous
    );
    pkg.get(path)?;
    let ty = types.get(&format!("/{path}")).context(Error::Ambiguous)?;
    let fmt = match (path, ty.as_str()) {
        (
            "xl/workbook.xml",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
        ) => "xlsx",
        ("xl/workbook.xml", "application/vnd.ms-excel.sheet.macroEnabled.main+xml") => "xlsm",
        ("xl/workbook.bin", "application/vnd.ms-excel.sheet.binary.macroEnabled.main") => "xlsb",
        (
            "word/document.xml",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
        ) => "docx",
        _ => anyhow::bail!(Error::Unsupported),
    };
    Ok((fmt.into(), types))
}

#[derive(Default)]
pub struct Workbook<'a> {
    pub sheets: Vec<Value>,
    pub print_areas: BTreeMap<usize, String>,
    pub styles: usize,
    pub style_numfmts: Vec<crate::xlsx::numfmt::NumFmtSpec>,
    pub cell_metadata: crate::xlsx::metadata::CellMetadataIndex,
    pub macro_present_unexecuted: bool,
    pub strings: crate::opc::sst_arena::SstArena<'a>,
    pub ranges: Vec<(usize, usize)>,
    pub style_path: Option<String>,
    pub string_path: Option<String>,
    pub date1904: bool,
}

fn path(target: &str) -> Result<String> {
    let joined = target
        .strip_prefix('/')
        .map(str::to_owned)
        .unwrap_or_else(|| format!("xl/{target}"));
    let mut out = vec![];
    for seg in joined.split('/') {
        match seg {
            "" | "." => anyhow::bail!(Error::Ambiguous),
            ".." => {
                out.pop().context(Error::Ambiguous)?;
            }
            s => out.push(s),
        }
    }
    ensure!(!out.is_empty(), Error::Ambiguous);
    Ok(out.join("/"))
}
pub fn workbook<'a>(
    pkg: &Package,
    types: &BTreeMap<String, String>,
    sst: crate::opc::sst_arena::SstArena<'a>,
    mut checkpoint: impl FnMut(&str, usize) -> Result<()>,
) -> Result<Workbook<'a>> {
    let parts = relationships(pkg.get("xl/_rels/workbook.xml.rels")?)?;
    let mut book = Workbook {
        strings: sst,
        ..Workbook::default()
    };
    let (mut used, mut names, mut ids) = (BTreeSet::new(), BTreeSet::new(), BTreeSet::new());
    let mut active_print_sheet: Option<usize> = None;
    let mut print_buf = String::new();
    scan(pkg.get("xl/workbook.xml")?, MAIN, "workbook", |t, pos| {
        match t {
            Token::Start("workbookPr", a) => {
                book.date1904 = matches!(a["date1904"].as_str(), Some("1" | "true"))
            }
            Token::Start("definedName", a) if a["name"].as_str() == Some("_xlnm.Print_Area") => {
                active_print_sheet = a["localSheetId"]
                    .as_str()
                    .and_then(|s| s.parse::<usize>().ok());
                print_buf.clear();
            }
            Token::Text(s) if active_print_sheet.is_some() => {
                print_buf.push_str(&s);
            }
            Token::End("definedName") => {
                if let Some(idx) = active_print_sheet.take() {
                    let trimmed = print_buf.trim();
                    if !trimmed.is_empty() {
                        book.print_areas.insert(idx, trimmed.to_owned());
                    }
                    print_buf.clear();
                }
            }
            Token::Start("sheet", a) => {
                if book.sheets.is_empty() {
                    checkpoint("xml", pos)?;
                }
                let id = field(&a, "r:id")?;
                let (kind, target) = parts.get(id).context(Error::Ambiguous)?;
                let path = path(target)?;
                let name = field(&a, "name")?;
                let visibility = a["state"].as_str().unwrap_or("visible");
                let sheet_id = field(&a, "sheetId")?.parse::<u32>()?;
                ensure!(
                    ids.insert(sheet_id)
                        && sheet_id > 0
                        && names.insert(name.to_lowercase())
                        && used.insert(path.clone())
                        && matches!(visibility, "visible" | "hidden" | "veryHidden"),
                    Error::Ambiguous
                );
                if kind == "worksheet" {
                    ensure!(types.get(&format!("/{path}")).is_some_and(|s|s=="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"), Error::Ambiguous);
                }
                book.sheets.push(json!({"path":path,"id":id,"sheetId":sheet_id,"name":name,"visibility":visibility,"kind":kind}));
            }
            _ => {}
        }
        Ok(())
    })?;
    ensure!(
        !book.sheets.is_empty()
            && parts
                .values()
                .filter(|(k, _)| k == "worksheet")
                .all(|(_, v)| path(v).is_ok_and(|p| used.contains(&p))),
        Error::Ambiguous
    );
    for (kind, target) in parts.values() {
        let key = path(target)?;
        match kind.as_str() {
            "styles" => {
                let mut active = false;
                let mut custom_fmts = BTreeMap::<u32, crate::xlsx::numfmt::NumFmtSpec>::new();
                ensure!(
                    book.style_path.replace(key.clone()).is_none(),
                    Error::Ambiguous
                );
                scan(pkg.get(&key)?, MAIN, "styleSheet", |t, _| {
                    match t {
                        Token::Start("numFmt", a) => {
                            if let (Ok(id), Some(code)) = (
                                field(&a, "numFmtId").and_then(|s| Ok(s.parse::<u32>()?)),
                                a["formatCode"].as_str(),
                            ) && let Ok(spec) = crate::xlsx::numfmt::parse_numfmt(id, code)
                            {
                                custom_fmts.insert(id, spec);
                            }
                        }
                        Token::Start("cellXfs", _) => active = true,
                        Token::End("cellXfs") => active = false,
                        Token::Start("xf", a) if active => {
                            book.styles += 1;
                            let nf_id = a["numFmtId"]
                                .as_str()
                                .and_then(|s| s.parse::<u32>().ok())
                                .unwrap_or(0);
                            let spec = custom_fmts
                                .get(&nf_id)
                                .cloned()
                                .or_else(|| crate::xlsx::numfmt::builtin_numfmt(nf_id))
                                .unwrap_or(crate::xlsx::numfmt::NumFmtSpec {
                                    id: nf_id,
                                    code: "General".into(),
                                    kind: crate::xlsx::numfmt::NumFmtKind::General,
                                    sections: 1,
                                });
                            book.style_numfmts.push(spec);
                        }
                        _ => {}
                    }
                    Ok(())
                })?;
            }
            "sheetMetadata" | "metadata" => {
                if let Ok(xml) = pkg.get(&key) {
                    book.cell_metadata = crate::xlsx::metadata::parse_metadata(xml)?;
                }
            }
            k if k.ends_with("vbaProject") => {
                book.macro_present_unexecuted = true;
            }
            "sharedStrings" => {
                ensure!(
                    book.string_path.replace(key.clone()).is_none(),
                    Error::Ambiguous
                );
                let xml = pkg.get(&key)?;
                let (mut item, mut text, mut phonetic) = (None, false, false);
                let mut buf = String::new();
                scan(xml, MAIN, "sst", |t, pos| {
                    match t {
                        Token::Start("si", _) => {
                            ensure!(
                                item.replace(pos).is_none() && book.strings.len() < 500000,
                                Error::Limit
                            );
                            buf.clear();
                        }
                        Token::Start("rPh", _) => phonetic = true,
                        Token::End("rPh") => phonetic = false,
                        Token::Start("t", _) => text = true,
                        Token::End("t") => text = false,
                        Token::Text(s) if text && !phonetic => buf.push_str(&s),
                        Token::End("si") => {
                            let start = item.take().context(Error::MissingString)?;
                            if book.strings.is_empty() {
                                checkpoint("sst", pos)?;
                            }
                            book.ranges.push((start, pos));
                            book.strings.push(&buf)?;
                        }
                        _ => {}
                    }
                    Ok(())
                })?;
            }
            _ => {}
        }
    }
    if book.cell_metadata.is_empty()
        && let Ok(meta_xml) = pkg.get("xl/metadata.xml")
    {
        book.cell_metadata = crate::xlsx::metadata::parse_metadata(meta_xml)?;
    }
    if pkg
        .files
        .keys()
        .any(|k| k.eq_ignore_ascii_case("xl/vbaProject.bin"))
    {
        book.macro_present_unexecuted = true;
    }
    Ok(book)
}

#[cfg(test)]
mod tests {
    use super::path;

    #[test]
    fn normalizes_parent_segments_within_package_only() {
        assert_eq!(
            path("../customXml/item1.xml").unwrap(),
            "customXml/item1.xml"
        );
        assert_eq!(
            path("worksheets/sheet1.xml").unwrap(),
            "xl/worksheets/sheet1.xml"
        );
        assert!(path("../../etc/passwd").is_err());
        assert!(path("/../escape.xml").is_err());
    }
}
