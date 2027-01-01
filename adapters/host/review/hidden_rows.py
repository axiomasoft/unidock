"""Lazy bounded XLSX hidden-row reader for Review Studio on-demand expansion.

Stdlib-only (zipfile + expat + ElementTree), fail-closed against DTD/ENTITY expansion,
zip bombs, and workbook relationship path traversal. Zero domain lexemes.
"""

from __future__ import annotations

import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, NoReturn
from xml.parsers import expat

_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_NS = {"m": _MAIN_NS}
_MAX_XML_BYTES = 64 * 1024 * 1024
_MAX_LIMIT = 2000
_PART_RE = re.compile(r"^sheet([1-9][0-9]{0,4})$")
_CELL_REF_RE = re.compile(r"^([A-Z]{1,3})([1-9][0-9]{0,6})$")


def _forbid_dtd(*_args: object) -> NoReturn:
    raise ValueError("xml_dtd_forbidden")


def _qualify_expat_name(name: str) -> str:
    if " " not in name:
        return name
    uri, local = name.rsplit(" ", 1)
    return f"{{{uri}}}{local}"


def _parse_xml_bytes(raw: bytes) -> ET.Element:
    parser = expat.ParserCreate(namespace_separator=" ")
    parser.buffer_text = True
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    parser.StartDoctypeDeclHandler = _forbid_dtd
    parser.EntityDeclHandler = _forbid_dtd
    parser.UnparsedEntityDeclHandler = _forbid_dtd
    parser.ExternalEntityRefHandler = _forbid_dtd
    parser.NotationDeclHandler = _forbid_dtd

    stack: list[ET.Element] = []
    root_box: list[ET.Element] = []

    def _on_start(name: str, attrs: dict[str, str]) -> None:
        qattrs = {_qualify_expat_name(k): v for k, v in attrs.items()}
        elem = ET.Element(_qualify_expat_name(name), qattrs)
        if stack:
            stack[-1].append(elem)
        else:
            root_box.append(elem)
        stack.append(elem)

    def _on_end(_name: str) -> None:
        stack.pop()

    def _on_data(data: str) -> None:
        if not stack:
            return
        parent = stack[-1]
        if len(parent) == 0:
            parent.text = data if parent.text is None else parent.text + data
        else:
            last = parent[-1]
            last.tail = data if last.tail is None else last.tail + data

    parser.StartElementHandler = _on_start
    parser.EndElementHandler = _on_end
    parser.CharacterDataHandler = _on_data
    try:
        parser.Parse(raw, True)
    except expat.ExpatError as exc:
        raise ValueError(f"xml_parse_error:{exc}") from exc
    if not root_box:
        raise ValueError("xml_parse_error:empty_document")
    return root_box[0]


def _read_zip_xml(zf: zipfile.ZipFile, member: str) -> ET.Element:
    info = zf.getinfo(member)
    if info.file_size > _MAX_XML_BYTES:
        raise ValueError(f"xml_part_too_large:{member}")
    raw = zf.read(info)
    if len(raw) > _MAX_XML_BYTES:
        raise ValueError(f"xml_part_too_large:{member}")
    return _parse_xml_bytes(raw)


def _normalize_xl_target(target: str) -> str:
    raw = target.replace("\\", "/").strip()
    joined = raw.lstrip("/") if not raw or ":" in raw or raw.startswith("/") else f"xl/{raw}"
    norm = posixpath.normpath(joined)
    if norm.startswith("..") or norm.startswith("/") or ".." in norm.split("/"):
        raise ValueError("unsafe_workbook_target")
    return norm


def _resolve_worksheet_member(zf: zipfile.ZipFile, part: str) -> str:
    m = _PART_RE.fullmatch(part.strip())
    if m is None:
        raise ValueError(f"invalid_sheet_part:{part}")
    sheet_idx = int(m.group(1)) - 1
    rels_root = _read_zip_xml(zf, "xl/_rels/workbook.xml.rels")
    rels: dict[str, str] = {}
    for rel in rels_root.findall(f"{{{_PKG_REL_NS}}}Relationship"):
        rid = rel.attrib.get("Id")
        tgt = rel.attrib.get("Target")
        mode = rel.attrib.get("TargetMode", "Internal")
        if rid and tgt and mode == "Internal":
            rels[rid] = _normalize_xl_target(tgt)
    wb_root = _read_zip_xml(zf, "xl/workbook.xml")
    sheets = wb_root.findall(".//m:sheets/m:sheet", _NS)
    if sheet_idx < 0 or sheet_idx >= len(sheets):
        raise FileNotFoundError(f"sheet_part_not_found:{part}")
    rid = sheets[sheet_idx].attrib.get(f"{{{_REL_NS}}}id")
    if not rid or rid not in rels:
        raise FileNotFoundError(f"sheet_rel_missing:{part}")
    member = rels[rid]
    if member not in zf.namelist():
        raise FileNotFoundError(f"sheet_xml_missing:{member}")
    return member


def _load_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    root = _read_zip_xml(zf, "xl/sharedStrings.xml")
    out: list[str] = []
    for si in root.findall("m:si", _NS):
        parts: list[str] = []
        for elem in si.iter():
            tag = elem.tag.rsplit("}", 1)[-1]
            if tag == "t" and elem.text:
                parts.append(elem.text)
        out.append("".join(parts))
    return out


def _col_letters_to_idx(letters: str) -> int:
    val = 0
    for ch in letters:
        val = val * 26 + (ord(ch) - ord("A") + 1)
    return val - 1


def _extract_cell_text(cell_el: ET.Element, sst: list[str]) -> str:
    ctype = cell_el.attrib.get("t", "n")
    if ctype == "inlineStr":
        is_el = cell_el.find("m:is", _NS)
        if is_el is None:
            return ""
        return "".join(t.text or "" for t in is_el.findall(".//m:t", _NS))
    v_el = cell_el.find("m:v", _NS)
    if v_el is None or v_el.text is None:
        return ""
    if ctype == "s":
        try:
            idx = int(v_el.text)
        except ValueError:
            return ""
        return sst[idx] if 0 <= idx < len(sst) else ""
    return v_el.text


def _parse_row_cells(row_el: ET.Element, sst: list[str]) -> list[dict[str, Any]]:
    cells: list[dict[str, Any]] = []
    for cell_el in row_el.findall("m:c", _NS):
        ref = cell_el.attrib.get("r", "")
        cm = _CELL_REF_RE.fullmatch(ref)
        if cm is None:
            continue
        text = _extract_cell_text(cell_el, sst)
        if not text.strip():
            continue
        cells.append(
            {
                "ref": ref,
                "col": _col_letters_to_idx(cm.group(1)),
                "text": text,
                "type": cell_el.attrib.get("t", "n"),
            }
        )
    cells.sort(key=lambda item: item["col"])
    return cells


def read_xlsx_hidden_rows(
    orig_path: Path,
    *,
    part: str,
    row_start: int,
    row_end: int,
    offset: int = 0,
    limit: int = 500,
) -> dict[str, Any]:
    """Read non-empty rows inside 0-based inclusive [row_start..row_end] from an XLSX/XLSM file."""
    if row_start < 0 or row_end < row_start:
        raise ValueError("invalid_row_range")
    if offset < 0:
        raise ValueError("invalid_offset")
    eff_limit = max(1, min(_MAX_LIMIT, int(limit)))
    r_lo_1 = row_start + 1
    r_hi_1 = row_end + 1
    if not orig_path.is_file() or orig_path.is_symlink():
        raise FileNotFoundError("original_not_found")
    with zipfile.ZipFile(orig_path, "r") as zf:
        member = _resolve_worksheet_member(zf, part)
        sst = _load_shared_strings(zf)
        ws_root = _read_zip_xml(zf, member)
    total_rows = 0
    out_rows: list[dict[str, Any]] = []
    for row_el in ws_root.findall(".//m:sheetData/m:row", _NS):
        raw_rn = row_el.attrib.get("r")
        if not raw_rn or not raw_rn.isdigit():
            continue
        rn_1 = int(raw_rn)
        if rn_1 < r_lo_1:
            continue
        if rn_1 > r_hi_1:
            break
        cells = _parse_row_cells(row_el, sst)
        if not cells:
            continue
        total_rows += 1
        if total_rows > offset and len(out_rows) < eff_limit:
            out_rows.append(
                {
                    "row": rn_1 - 1,
                    "hidden": row_el.attrib.get("hidden") in ("1", "true"),
                    "cells": cells,
                }
            )
    return {
        "schema": "review-hidden-rows/1",
        "part": part,
        "row_start": row_start,
        "row_end": row_end,
        "total_rows": total_rows,
        "offset": offset,
        "truncated": total_rows > (offset + len(out_rows)),
        "rows": out_rows,
    }
