"""Pure-Python OOXML/ODF/XML/ZIP emitters with adversarial office and container traps."""

from __future__ import annotations

import importlib.util
import io
from xml.sax.saxutils import escape
import zipfile

from tools.chaos_gen.axes import AxisVector
from tools.chaos_gen.ir import DocIR


def probe_office_backends() -> dict[str, bool]:
    """Probe availability of optional external office libraries without failing."""
    return {
        "openpyxl": importlib.util.find_spec("openpyxl") is not None,
        "odf": importlib.util.find_spec("odf") is not None,
        "docx": importlib.util.find_spec("docx") is not None,
        "xlsxwriter": importlib.util.find_spec("xlsxwriter") is not None,
        "rust_xlsxwriter": importlib.util.find_spec("rust_xlsxwriter") is not None,
    }


def _first_table_rows(doc_ir: DocIR) -> list[list[str]]:
    for page in doc_ir.pages:
        for block in page.blocks:
            if block.table is not None:
                grid = [[""] * block.table.cols for _ in range(block.table.rows)]
                for cell in block.table.cells:
                    if 0 <= cell.row < block.table.rows and 0 <= cell.col < block.table.cols:
                        grid[cell.row][cell.col] = cell.text
                return grid
    return [["code", "qty", "total"], ["ITEM-1", "1", "1.00"]]


def emit_xlsx_bytes(doc_ir: DocIR, axis_vec: AxisVector) -> bytes:
    """Emit minimal valid XLSX with optional broken formula cache and hidden sheet."""
    rows = _first_table_rows(doc_ir)
    stale_cache = axis_vec.office_traps == "stale_formula_cache"
    row_xml: list[str] = []
    for r_idx, row in enumerate(rows, 1):
        cells_xml: list[str] = []
        for c_idx, val in enumerate(row):
            col_ch = chr(ord("A") + (c_idx % 26))
            ref = f"{col_ch}{r_idx}"
            if r_idx > 1 and c_idx == len(row) - 1 and len(row) >= 4:
                cached = "999999.99" if stale_cache else val.replace(",", ".").replace(" ", "")
                cells_xml.append(
                    f'<c r="{ref}"><f>B{r_idx}*D{r_idx}</f><v>{escape(cached)}</v></c>'
                )
            else:
                cells_xml.append(
                    f'<c r="{ref}" t="inlineStr"><is><t>{escape(val)}</t></is></c>'
                )
        row_xml.append(f'<row r="{r_idx}">{"".join(cells_xml)}</row>')

    sheet1 = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(row_xml)}</sheetData>'
        '</worksheet>'
    )
    sheet2 = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>HIDDEN_CONTEXT</t></is></c></row></sheetData>'
        '</worksheet>'
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets>'
        '<sheet name="Data" sheetId="1" r:id="rId1"/>'
        '<sheet name="HiddenTrap" sheetId="2" state="hidden" r:id="rId2"/>'
        '</sheets></workbook>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>'
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>'
        '</Relationships>'
    )
    ctypes = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '</Types>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", ctypes)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/worksheets/sheet1.xml", sheet1)
        zf.writestr("xl/worksheets/sheet2.xml", sheet2)
    return buf.getvalue()


def emit_ods_bytes(doc_ir: DocIR, axis_vec: AxisVector) -> bytes:
    """Emit minimal valid ODS with optional table:number-columns-repeated='1024' trap."""
    rows = _first_table_rows(doc_ir)
    use_repeat = axis_vec.office_traps == "ods_repeated_1024" or True
    row_xml: list[str] = []
    for row in rows:
        cells = [f'<table:table-cell office:value-type="string"><text:p>{escape(v)}</text:p></table:table-cell>' for v in row]
        if use_repeat:
            cells.append('<table:table-cell table:number-columns-repeated="1024"/>')
        row_xml.append(f'<table:table-row>{"".join(cells)}</table:table-row>')
    content = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content '
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
        '<office:body><office:spreadsheet>'
        f'<table:table table:name="Sheet1">{"".join(row_xml)}</table:table>'
        '</office:spreadsheet></office:body></office:document-content>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", "application/vnd.oasis.opendocument.spreadsheet", compress_type=zipfile.ZIP_STORED)
        zf.writestr("content.xml", content)
    return buf.getvalue()


def emit_docx_bytes(doc_ir: DocIR, axis_vec: AxisVector) -> bytes:
    """Emit minimal valid DOCX with w:ins, w:del, w:vanish, and mc:AlternateContent traps."""
    rows = _first_table_rows(doc_ir)
    tr_xml: list[str] = []
    for row in rows:
        tcs = "".join(f"<w:tc><w:p><w:r><w:t>{escape(v)}</w:t></w:r></w:p></w:tc>" for v in row)
        tr_xml.append(f"<w:tr>{tcs}</w:tr>")
    track_xml = (
        '<w:p>'
        '<w:ins w:id="1" w:author="a"><w:r><w:t>INSERTED_VAL</w:t></w:r></w:ins>'
        '<w:del w:id="2" w:author="b"><w:r><w:delText>DELETED_VAL</w:delText></w:r></w:del>'
        '<w:r><w:rPr><w:vanish/></w:rPr><w:t>HIDDEN_VANISH_TEXT</w:t></w:r>'
        '</w:p>'
        '<mc:AlternateContent>'
        '<mc:Choice Requires="wps"><w:p><w:r><w:t>ALT_CHOICE</w:t></w:r></w:p></mc:Choice>'
        '<mc:Fallback><w:p><w:r><w:t>ALT_FALLBACK</w:t></w:r></w:p></mc:Fallback>'
        '</mc:AlternateContent>'
    )
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
        f'<w:body><w:tbl>{"".join(tr_xml)}</w:tbl>{track_xml}</w:body></w:document>'
    )
    if axis_vec.office_traps == "docx_track_changes":
        pass  # Always includes full track-changes/vanish/AlternateContent suite.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", doc_xml)
    return buf.getvalue()


def emit_xml_bytes(doc_ir: DocIR) -> bytes:
    """Emit neutral structured XML representation of DocIR."""
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<document doc_key="{escape(doc_ir.doc_key)}" family_id="{escape(doc_ir.family_id)}">',
    ]
    for mod in doc_ir.global_modifiers:
        parts.append(
            f'<modifier kind="{escape(mod.kind)}" factor="{escape(format(mod.factor, "f"))}" '
            f'scope="{escape(mod.scope)}"/>'
        )
    for page in doc_ir.pages:
        parts.append(f'<page number="{page.page}">')
        for block in page.blocks:
            parts.append(
                f'<block id="{escape(block.block_id)}" role="{escape(block.role)}" '
                f'state="{escape(block.value_state)}">{escape(block.text)}</block>'
            )
        parts.append("</page>")
    parts.append("</document>")
    return "\n".join(parts).encode("utf-8")


def emit_container_zip_bytes(doc_ir: DocIR, axis_vec: AxisVector) -> bytes:
    """Emit nested ZIP container with duplicate member names and optional inaccessible branch."""
    inner_buf = io.BytesIO()
    with zipfile.ZipFile(inner_buf, "w", compression=zipfile.ZIP_DEFLATED) as inner:
        inner.writestr("payload.xml", emit_xml_bytes(doc_ir))
        inner.writestr("sub/payload.xml", emit_xml_bytes(doc_ir))
    inner_bytes = inner_buf.getvalue()

    outer_buf = io.BytesIO()
    with zipfile.ZipFile(outer_buf, "w", compression=zipfile.ZIP_DEFLATED) as outer:
        outer.writestr("a/nested.zip", inner_bytes)
        outer.writestr("b/payload.xml", emit_xml_bytes(doc_ir))
        if axis_vec.container_encoding == "inaccessible_branch":
            outer.writestr("restricted/UNAVAILABLE.marker", b"inaccessible_branch")
    return outer_buf.getvalue()
