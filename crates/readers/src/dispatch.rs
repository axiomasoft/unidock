//! Document format reader registry and bounded streaming block emitter.

use super::*;
use anyhow::{Context, ensure};
use serde_json::json;
use std::collections::BTreeMap;
use unidock_model::{Error, hash, hash_json, json_encoded_len};

pub(crate) type Emit<'a> = dyn FnMut(Value) -> Result<()> + 'a;

pub(crate) struct Blocks<'a> {
    emit: &'a mut Emit<'a>,
    part: String,
    group: bool,
    rows: Vec<Value>,
    size: usize,
    proof: Vec<String>,
}

impl Blocks<'_> {
    fn send(&mut self, data: Value) -> Result<()> {
        let n = self.proof.len();
        self.proof.push(hash_json(&data)?);
        let mut msg = json!({"op":"Block","part":self.part,"n":n});
        msg["data"] = data;
        (self.emit)(msg)
    }

    fn flush(&mut self) -> Result<()> {
        self.size = 0;
        if !self.rows.is_empty() {
            let rows = std::mem::take(&mut self.rows);
            let mut data = json!({"v":1,"kind":"rows","cells":{},"strings":{}});
            data["records"] = Value::Array(rows);
            self.send(data)?;
        }
        Ok(())
    }

    pub fn push(&mut self, row: Value) -> Result<()> {
        let raw_len = json_encoded_len(&row)?;
        if raw_len > 1_048_576 {
            self.flush()?;
            let normalized = unidock_model::normalize_value_nfc(&row);
            let raw = serde_json::to_string(&normalized)?;
            ensure!(raw.len() <= 24 << 20, Error::Limit);
            let mut start = 0;
            let mut segment = 0;
            let sha = hash(&raw);
            while start < raw.len() {
                let mut end = unidock_model::segment_split_point(
                    &raw,
                    start,
                    unidock_model::SEGMENT_WINDOW_MIN,
                    unidock_model::SEGMENT_WINDOW_MAX,
                );
                let packet = loop {
                    let candidate = json!({
                        "row": normalized["row"],
                        "record": sha,
                        "segment": segment,
                        "range": [start, end],
                        "last": end == raw.len(),
                        "fragment": &raw[start..end],
                        "cells": {},
                        "strings": {}
                    });
                    if json_encoded_len(&candidate)? <= 1_048_576 {
                        break candidate;
                    }
                    ensure!(end > start + 1, Error::Limit);
                    let shrink = ((end - start) / 2).max(1);
                    end = raw
                        .floor_char_boundary(start + shrink)
                        .max(raw.ceil_char_boundary(start + 1).min(raw.len()));
                };
                self.send(packet)?;
                segment += 1;
                start = end;
            }
            return Ok(());
        }
        if !self.group || raw_len > 65000 {
            self.flush()?;
            return self.send(row);
        }
        if self.rows.len() >= 128 || self.size + raw_len > 65000 {
            self.flush()?
        }
        self.size += raw_len;
        self.rows.push(row);
        Ok(())
    }
}

pub(crate) fn deliver(
    catalog: Value,
    emit: Option<&mut Emit>,
    mut render: impl FnMut(usize, &Value, &mut Blocks) -> Result<Option<&'static str>>,
) -> Result<Value> {
    ensure!(json_encoded_len(&catalog)? < 1_048_000, Error::Limit);
    let Some(emit) = emit else { return Ok(catalog) };
    emit(json!({"op":"Inventory","data":catalog}))?;
    let locators = catalog["sheets"].as_array().context("parts")?;
    let mut proofs = vec![];
    for (i, loc) in locators.iter().enumerate() {
        let part = loc["part"].as_str().context("part")?.to_owned();
        emit(json!({"op":"Part","part":part,"ordinal":i,"locator":loc}))?;
        let mut blocks = Blocks {
            emit,
            part: part.clone(),
            group: loc["grouped"] == true,
            rows: vec![],
            size: 0,
            proof: vec![],
        };
        let gap = render(i, loc, &mut blocks)?;
        blocks.flush()?;
        proofs.push(hash_json(&json!([loc, blocks.proof, gap]))?);
        if let Some(reason) = gap {
            emit(json!({"op":"Gap","part":part,"reason":reason}))?;
        }
    }
    Ok(
        json!({"op":"End","count":locators.len(),"proof":hash_json(&json!(proofs))?,"inventory":catalog["inventory"],"styles":catalog["styles"],"strings":catalog["strings"]}),
    )
}

/// Pluggable document format reader registered in `FORMAT_READERS`.
pub(crate) trait FormatReader: Sync {
    #[allow(dead_code)]
    fn name(&self) -> &'static str;

    fn matches_raw(&self, _input: &[u8]) -> bool {
        false
    }

    fn read_raw(&self, _input: &[u8], _emit: Option<&mut Emit>) -> Result<Value> {
        bail!(Error::Unsupported)
    }

    fn matches_package(&self, _pkg: &archive::Package<'_>, _opc_fmt: Option<&str>) -> bool {
        false
    }

    fn read_package(
        &self,
        _pkg: &archive::Package<'_>,
        _opc_fmt: Option<&str>,
        _opc_types: Option<&BTreeMap<String, String>>,
        _office: &Office<'_>,
        _emit: Option<&mut Emit>,
    ) -> Result<Value> {
        bail!(Error::Unsupported)
    }
}

#[cfg(feature = "office")]
struct PlainFormatReader;

#[cfg(feature = "office")]
impl FormatReader for PlainFormatReader {
    fn name(&self) -> &'static str {
        "plain"
    }

    fn matches_raw(&self, input: &[u8]) -> bool {
        !input.starts_with(b"PK")
    }

    fn read_raw(&self, input: &[u8], emit: Option<&mut Emit>) -> Result<Value> {
        office::plain(input, emit)
    }
}

#[cfg(feature = "office")]
struct GsfxFormatReader;

#[cfg(feature = "office")]
impl FormatReader for GsfxFormatReader {
    fn name(&self) -> &'static str {
        "gsfx"
    }

    fn matches_package(&self, pkg: &archive::Package<'_>, _opc_fmt: Option<&str>) -> bool {
        office::gsfx::candidate(pkg)
    }

    fn read_package(
        &self,
        pkg: &archive::Package<'_>,
        _opc_fmt: Option<&str>,
        _opc_types: Option<&BTreeMap<String, String>>,
        _office: &Office<'_>,
        emit: Option<&mut Emit>,
    ) -> Result<Value> {
        office::gsfx::read(pkg, emit)
    }
}

struct OdsFormatReader;

impl FormatReader for OdsFormatReader {
    fn name(&self) -> &'static str {
        "ods"
    }

    fn matches_package(&self, pkg: &archive::Package<'_>, _opc_fmt: Option<&str>) -> bool {
        pkg.files.get("mimetype").copied()
            == Some(b"application/vnd.oasis.opendocument.spreadsheet")
            && pkg.files.contains_key("content.xml")
    }

    fn read_package(
        &self,
        pkg: &archive::Package<'_>,
        _opc_fmt: Option<&str>,
        _opc_types: Option<&BTreeMap<String, String>>,
        _office: &Office<'_>,
        emit: Option<&mut Emit>,
    ) -> Result<Value> {
        #[cfg(feature = "office")]
        {
            office::ods(pkg, emit)
        }
        #[cfg(not(feature = "office"))]
        {
            let _ = (pkg, emit);
            bail!(Error::Unsupported)
        }
    }
}

struct DocxFormatReader;

impl FormatReader for DocxFormatReader {
    fn name(&self) -> &'static str {
        "docx"
    }

    fn matches_package(&self, _pkg: &archive::Package<'_>, opc_fmt: Option<&str>) -> bool {
        opc_fmt == Some("docx")
    }

    fn read_package(
        &self,
        pkg: &archive::Package<'_>,
        _opc_fmt: Option<&str>,
        _opc_types: Option<&BTreeMap<String, String>>,
        _office: &Office<'_>,
        emit: Option<&mut Emit>,
    ) -> Result<Value> {
        #[cfg(feature = "office")]
        {
            office::word(pkg, emit)
        }
        #[cfg(not(feature = "office"))]
        {
            let _ = (pkg, emit);
            bail!(Error::Unsupported)
        }
    }
}

struct XlsbFormatReader;

impl FormatReader for XlsbFormatReader {
    fn name(&self) -> &'static str {
        "xlsb"
    }

    fn matches_package(&self, _pkg: &archive::Package<'_>, opc_fmt: Option<&str>) -> bool {
        opc_fmt == Some("xlsb")
    }

    fn read_package(
        &self,
        pkg: &archive::Package<'_>,
        _opc_fmt: Option<&str>,
        _opc_types: Option<&BTreeMap<String, String>>,
        office: &Office<'_>,
        emit: Option<&mut Emit>,
    ) -> Result<Value> {
        #[cfg(feature = "office")]
        {
            let mut sst_guard = office.sst.as_ref().map(|s| s.borrow_mut());
            let sst_arena = match sst_guard.as_mut() {
                Some(buf) => opc::sst_arena::SstArena::from_mapped(buf),
                None => opc::sst_arena::SstArena::in_memory(unidock_model::EXPANDED),
            };
            office::xlsb::read(pkg, sst_arena, emit)
        }
        #[cfg(not(feature = "office"))]
        {
            let _ = (pkg, office, emit);
            bail!(Error::Unsupported)
        }
    }
}

struct XlsxFormatReader;

impl FormatReader for XlsxFormatReader {
    fn name(&self) -> &'static str {
        "xlsx"
    }

    fn matches_package(&self, _pkg: &archive::Package<'_>, opc_fmt: Option<&str>) -> bool {
        opc_fmt.is_some()
    }

    fn read_package(
        &self,
        pkg: &archive::Package<'_>,
        opc_fmt: Option<&str>,
        opc_types: Option<&BTreeMap<String, String>>,
        office: &Office<'_>,
        mut emit: Option<&mut Emit>,
    ) -> Result<Value> {
        let fmt = opc_fmt.context(Error::Unsupported)?;
        let types = opc_types.context(Error::Unsupported)?;
        let mut sst_guard = office.sst.as_ref().map(|s| s.borrow_mut());
        let sst_arena = match sst_guard.as_mut() {
            Some(buf) => opc::sst_arena::SstArena::from_mapped(buf),
            None => opc::sst_arena::SstArena::in_memory(unidock_model::EXPANDED),
        };
        let book = opc::workbook(pkg, types, sst_arena, |layer, pos| {
            if let Some(writer) = emit.as_mut() {
                writer(json!({"op":"Checkpoint","layer":layer,"offset":pos}))?;
            }
            Ok(())
        })?;
        let mut parts = book.sheets.clone();
        for (i, s) in parts.iter_mut().enumerate() {
            s["part"] = json!(format!("sheet{}", i + 1));
            s["format"] = json!(fmt);
            s["date1904"] = json!(book.date1904);
            if let Some(pa) = book.print_areas.get(&i) {
                s["print_area"] = json!(pa);
            }
            s["grouped"] = json!(
                pkg.get(opc::field(s, "path")?)
                    .is_ok_and(|d| d.len() > 65536)
            );
        }
        parts[0]["package"] = json!(pkg.inventory);
        if let Some(path) = &book.style_path {
            let xml = pkg.get(path)?;
            parts[0]["style_sha"] = json!(hash(xml));
            if xml.len() <= 256 << 10 {
                parts[0]["style_xml"] = json!(std::str::from_utf8(xml)?);
            } else {
                parts[0]["style_gap"] = json!("style_xml_limit");
            }
        }
        for item in &pkg.inventory {
            let path = opc::field(item, "name")?;
            let regular = !path.ends_with(".rels")
                && !matches!(
                    path,
                    "[Content_Types].xml" | "xl/workbook.xml" | "xl/calcChain.xml"
                )
                && !path.starts_with("docProps/")
                && !path.starts_with("xl/theme/")
                && !path.starts_with("xl/printerSettings/")
                && book.string_path.as_deref() != Some(path)
                && book.style_path.as_deref() != Some(path)
                && !book.sheets.iter().any(|s| s["path"] == path);
            let special = path.contains("/embeddings/")
                || path.contains("/media/")
                || (path.ends_with(".bin") && !path.starts_with("xl/printerSettings/"))
                || (path.contains("/externalLinks/") && !path.ends_with(".rels"))
                || path.contains("/drawings/")
                || path.contains("/comments")
                || path.contains("/threadedComments/")
                || path.contains("/pivotCache/")
                || path.contains("/charts/");
            if !path.ends_with('/') && (regular || special) {
                parts.push(json!({"grouped":true,"part":format!("member{}",item["index"]),"kind":"member","member":item,"path":path}));
            }
        }
        let mut catalog = json!({"format":fmt,"inventory":pkg.inventory,"sheets":parts,"styles":book.styles,"strings":book.strings.len()});
        if book.macro_present_unexecuted {
            catalog["macro_present_unexecuted"] = json!(true);
        }
        deliver(catalog, emit, |_, loc, blocks| {
            if loc["kind"] != "worksheet" {
                #[cfg(feature = "office")]
                if loc["kind"] == "member" {
                    return office::layer(pkg, loc, blocks);
                }
                return Ok(Some("unsupported_layer"));
            }
            let Ok(bytes) = pkg.get(opc::field(loc, "path")?) else {
                return Ok(Some("missing_sheet"));
            };
            let mut emit_error = None;
            let result = xlsx::rows(bytes, &book, loc, opc::field(loc, "part")?, |row| {
                if let Err(e) = blocks.push(row) {
                    emit_error = Some(e);
                    bail!("transport")
                }
                Ok(())
            });
            if let Some(e) = emit_error {
                return Err(e);
            }
            Ok(result.err().map(|e| match Error::from_anyhow(&e) {
                Some(Error::Limit) => "limit",
                Some(Error::MissingString) => "missing_string",
                Some(Error::FormulaConflict) => "formula_conflict",
                Some(Error::InvalidStyle) => "invalid_style",
                _ => "invalid_sheet",
            }))
        })
    }
}

/// Ordered static dispatch registry: raw readers run before ZIP unpack; non-OPC
/// package readers run before OPC content-type inspection; OPC readers run after.
static RAW_READERS: &[&dyn FormatReader] = &[
    #[cfg(feature = "office")]
    &PlainFormatReader,
];

static PRE_OPC_PACKAGE_READERS: &[&dyn FormatReader] = &[
    #[cfg(feature = "office")]
    &GsfxFormatReader,
    &OdsFormatReader,
];

static OPC_PACKAGE_READERS: &[&dyn FormatReader] =
    &[&DocxFormatReader, &XlsbFormatReader, &XlsxFormatReader];

impl Office<'_> {
    fn run(&self, input: &[u8], emit: Option<&mut Emit>) -> Result<Value> {
        for reader in RAW_READERS {
            if reader.matches_raw(input) {
                return reader.read_raw(input, emit);
            }
        }
        let mut scratch = self.scratch.borrow_mut();
        let pkg = archive::unpack(input, &mut scratch)?;
        for reader in PRE_OPC_PACKAGE_READERS {
            if reader.matches_package(&pkg, None) {
                return reader.read_package(&pkg, None, None, self, emit);
            }
        }
        let (fmt, types) = opc::main_part(&pkg)?;
        for reader in OPC_PACKAGE_READERS {
            if reader.matches_package(&pkg, Some(&fmt)) {
                return reader.read_package(&pkg, Some(&fmt), Some(&types), self, emit);
            }
        }
        bail!(Error::Unsupported)
    }
}

impl Reader for Office<'_> {
    fn probe(&self, input: &[u8]) -> Result<Value> {
        self.run(input, None)
    }

    fn visit(&self, input: &[u8], emit: &mut dyn FnMut(Value) -> Result<()>) -> Result<Value> {
        self.run(input, Some(emit))
    }
}

pub fn node_test() -> Result<()> {
    let xml = format!(
        r#"<worksheet xmlns="{}"><sheetData><row r="1"><c r="A1"><v>1.250</v></c></row></sheetData></worksheet>"#,
        markup::MAIN
    );
    let mut ok = false;
    xlsx::rows(
        xml.as_bytes(),
        &opc::Workbook::default(),
        &json!({"visibility":"visible"}),
        "sheet1",
        |r| {
            ok = r["cells"]["A1"]["cache"]["lexeme"] == "1.250";
            Ok(())
        },
    )?;
    ensure!(ok, "node");
    Ok(())
}
