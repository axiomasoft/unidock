"""Deterministic generator for 10 synthetic PDF trap fixtures (cohort='synthetic')."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import struct
import zlib

OUT_DIR = Path(__file__).resolve().parent


class PdfBuilder:
    def __init__(self, version: str = "1.7") -> None:
        self.version = version
        self.objects: list[bytes] = []

    def add(self, body: bytes | str) -> int:
        raw = body.encode("latin-1") if isinstance(body, str) else body
        self.objects.append(raw)
        return len(self.objects)

    def add_stream(self, headers: str, data: bytes) -> int:
        head = f"<< {headers} /Length {len(data)} >>\nstream\n".encode("latin-1")
        return self.add(head + data + b"\nendstream")

    def build(self, root_id: int, trailing: bytes = b"") -> bytes:
        buf = bytearray(f"%PDF-{self.version}\n%\xe2\xe3\xcf\xd3\n".encode("latin-1"))
        offsets = [0]
        for idx, body in enumerate(self.objects, 1):
            offsets.append(len(buf))
            buf.extend(f"{idx} 0 obj\n".encode("latin-1"))
            buf.extend(body)
            buf.extend(b"\nendobj\n")
        xref_off = len(buf)
        buf.extend(f"xref\n0 {len(self.objects) + 1}\n".encode("latin-1"))
        buf.extend(b"0000000000 65535 f \n")
        for off in offsets[1:]:
            buf.extend(f"{off:010d} 00000 n \n".encode("latin-1"))
        buf.extend(
            f"trailer\n<< /Size {len(self.objects) + 1} /Root {root_id} 0 R >>\n"
            f"startxref\n{xref_off}\n%%EOF\n".encode("latin-1")
        )
        if trailing:
            buf.extend(trailing)
        return bytes(buf)


def _single_page(
    b: PdfBuilder,
    *,
    mediabox: str = "[0 0 595 842]",
    contents_id: int | None = None,
    resources: str = "",
    annots: list[int] | None = None,
    extra_catalog: str = "",
    trailing: bytes = b"",
) -> bytes:
    parts = [f"/Type /Page /Parent 2 0 R /MediaBox {mediabox}"]
    if contents_id is not None:
        parts.append(f"/Contents {contents_id} 0 R")
    if resources:
        parts.append(f"/Resources << {resources} >>")
    if annots:
        refs = " ".join(f"{a} 0 R" for a in annots)
        parts.append(f"/Annots [{refs}]")
    page_body = "<< " + " ".join(parts) + " >>"
    # Reserve obj 1 = Catalog, obj 2 = Pages, obj 3 = Page.
    b.objects[0] = f"<< /Type /Catalog /Pages 2 0 R {extra_catalog} >>".encode("latin-1")
    b.objects[1] = b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>"
    b.objects[2] = page_body.encode("latin-1")
    return b.build(1, trailing=trailing)


def _reserve(b: PdfBuilder) -> None:
    b.add(b"")  # 1: Catalog
    b.add(b"")  # 2: Pages
    b.add(b"")  # 3: Page


def trap_01_flate_bomb() -> bytes:
    b = PdfBuilder()
    _reserve(b)
    compressed = zlib.compress(b"\x00" * (18 << 20), level=1)
    s = b.add_stream("/Filter /FlateDecode", compressed)
    return _single_page(b, contents_id=s)


def trap_02_xobject_cycle() -> bytes:
    b = PdfBuilder()
    _reserve(b)
    f1 = b.add(b"")
    f2 = b.add(b"")
    b.objects[f1 - 1] = (
        f"<< /Type /XObject /Subtype /Form /BBox [0 0 100 100] "
        f"/Resources << /XObject << /F2 {f2} 0 R >> >> /Length 6 >>\nstream\n/F2 Do\nendstream"
    ).encode("latin-1")
    b.objects[f2 - 1] = (
        f"<< /Type /XObject /Subtype /Form /BBox [0 0 100 100] "
        f"/Resources << /XObject << /F1 {f1} 0 R >> >> /Length 6 >>\nstream\n/F1 Do\nendstream"
    ).encode("latin-1")
    c = b.add_stream("", b"/F1 Do")
    return _single_page(b, contents_id=c, resources=f"/XObject << /F1 {f1} 0 R >>")


def _jbig2_segment(seg_num: int, seg_type: int, payload: bytes) -> bytes:
    flags = seg_type & 0x3F
    return struct.pack(">IBBBI", seg_num, flags, 0, 1, len(payload)) + payload


def trap_03_jbig2_lossy() -> bytes:
    b = PdfBuilder()
    _reserve(b)
    jb2 = (
        _jbig2_segment(0, 0, b"\x00\x00")   # symbol dictionary
        + _jbig2_segment(1, 6, b"\x00\x00") # immediate text region -> lossy risk
        + _jbig2_segment(2, 51, b"")        # end of file
    )
    img = b.add_stream(
        "/Type /XObject /Subtype /Image /Width 800 /Height 600 /ColorSpace /DeviceGray "
        "/BitsPerComponent 1 /Filter /JBIG2Decode",
        jb2,
    )
    c = b.add_stream("", b"q 400 0 0 300 50 50 cm /Im1 Do Q")
    return _single_page(b, contents_id=c, resources=f"/XObject << /Im1 {img} 0 R >>")


def trap_04_ocmd_ve() -> bytes:
    b = PdfBuilder()
    _reserve(b)
    ocg_on = b.add("<< /Type /OCG /Name (LayerOn) >>")
    ocg_off = b.add("<< /Type /OCG /Name (LayerOff) >>")
    ocmd_vis = b.add(f"<< /Type /OCMD /VE [/And {ocg_on} 0 R [/Not {ocg_off} 0 R]] >>")
    ocmd_hid = b.add(f"<< /Type /OCMD /VE [/And {ocg_on} 0 R {ocg_off} 0 R] >>")
    unclosed_form = b.add_stream(
        f"/Type /XObject /Subtype /Form /BBox [0 0 100 100] "
        f"/Resources << /Properties << /LOff {ocg_off} 0 R >> >>",
        b"/OC /LOff BDC (hidden_in_form) Tj",
    )
    font = b.add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    annot = b.add(f"<< /Type /Annot /Subtype /FreeText /OC {ocmd_hid} 0 R /Contents (hidden_note) /Rect [10 10 100 30] >>")
    c = b.add_stream(
        "",
        b"BT /F1 12 Tf /OC /LVis BDC (visible_ve) Tj EMC /OC /LHid BDC (hidden_ve) Tj EMC /FLeak Do (parent_ok) Tj ET",
    )
    oc_props = (
        f"/OCProperties << /OCGs [{ocg_on} 0 R {ocg_off} 0 R] "
        f"/D << /BaseState /OFF /ON [{ocg_on} 0 R] >> >>"
    )
    res = (
        f"/Font << /F1 {font} 0 R >> "
        f"/Properties << /LVis {ocmd_vis} 0 R /LHid {ocmd_hid} 0 R >> "
        f"/XObject << /FLeak {unclosed_form} 0 R >>"
    )
    return _single_page(b, contents_id=c, resources=res, annots=[annot], extra_catalog=oc_props)


def trap_05_broken_cmap() -> bytes:
    b = PdfBuilder()
    _reserve(b)
    # Custom Type1 font missing /ToUnicode with replacement/PUA characters.
    font = b.add("<< /Type /Font /Subtype /Type1 /BaseFont /BrokenCustomFont >>")
    txt = "(\xef\xbf\xbd\xee\x80\x81\xef\xbf\xbd 123)".encode("latin-1")
    c = b.add_stream("", b"BT /F1 14 Tf 50 700 Td " + txt + b" Tj ET")
    return _single_page(b, contents_id=c, resources=f"/Font << /F1 {font} 0 R >>")


def trap_06_vector_table_grid() -> bytes:
    b = PdfBuilder()
    _reserve(b)
    # 5 horizontal + 4 vertical lines forming a crisp 4x3 cell grid (5x4 vertices), plus noise/white/hatch.
    cmds = ["0 0 0 RG 0 0 0 rg 1 w"]
    for y in [700, 660, 620, 580, 540]:
        cmds.append(f"50 {y} m 450 {y} l S")
    for x in [50, 150, 280, 450]:
        if x == 280:
            cmds.append(f"{x - 1} 540 2 160 re f") # thin fill rule
        else:
            cmds.append(f"{x} 540 m {x} 700 l S")
    # Noise (<4 pt), diagonal hatch, and white-on-white distractor must all be filtered out.
    cmds.append("50 500 m 52 500 l S")
    cmds.append("50 480 m 120 420 l S")
    cmds.append("1 1 1 RG 50 450 m 450 450 l S")
    c = b.add_stream("", "\n".join(cmds).encode("latin-1"))
    return _single_page(b, contents_id=c)


def trap_07_cad_overflow_and_shx() -> bytes:
    b = PdfBuilder()
    _reserve(b)
    # 50,010 horizontal segments -> Channel A degrades cleanly to unobserved.
    lines = ["0 0 0 RG 0.5 w"]
    lines.extend("10 100 m 200 100 l S" for _ in range(50_010))
    c = b.add_stream("", "\n".join(lines).encode("latin-1"))
    shx = b.add(
        "<< /Type /Annot /Subtype /Text /T (AutoCAD SHX Text) "
        "/Contents (DN100 PN16) /Rect [400 20 520 40] >>"
    )
    return _single_page(b, contents_id=c, annots=[shx])


def trap_08_attachments_and_ext_ref() -> bytes:
    b = PdfBuilder()
    _reserve(b)
    ef1 = b.add_stream("", b"payload-1")
    fs1 = b.add(f"<< /Type /Filespec /F (../../evil/data.bin) /EF << /F {ef1} 0 R >> >>")
    ef2 = b.add_stream("", b"PK\x03\x04zip-archive")
    fs2 = b.add(f"<< /Type /Filespec /F (bundle.zip) /AFRelationship /Source /EF << /F {ef2} 0 R >> >>")
    ef3 = b.add_stream("", b"annot-file")
    fs3 = b.add(f"<< /Type /Filespec /F (note.txt) /EF << /F {ef3} 0 R >> >>")
    ef4 = b.add_stream("", b"portfolio-item")
    fs4 = b.add(f"<< /Type /Filespec /F (cover.txt) /EF << /F {ef4} 0 R >> >>")
    fs_url = b.add("<< /Type /Filespec /F (http://blocked.invalid/x.pdf) /FS /URL >>")
    annot_ok = b.add(f"<< /Type /Annot /Subtype /FileAttachment /FS {fs3} 0 R /Rect [10 10 30 30] >>")
    annot_url = b.add(f"<< /Type /Annot /Subtype /FileAttachment /FS {fs_url} 0 R /Rect [40 10 60 30] >>")
    extra = (
        f"/Names << /EmbeddedFiles << /Names [(data.bin) {fs1} 0 R] >> >> "
        f"/Collection << /D {fs4} 0 R >> "
        f"/AF [{fs2} 0 R]"
    )
    return _single_page(b, annots=[annot_ok, annot_url], extra_catalog=extra)


def trap_09_sig_shadow_acroform_xfa() -> bytes:
    b = PdfBuilder()
    _reserve(b)
    cms_hex = "301806092A864886F70D01070206096086480165030402013100"
    sig_val = b.add(f"<< /Type /Sig /ByteRange [0 100 110 50] /Contents <{cms_hex}> >>")
    sig_field = b.add(f"<< /FT /Sig /V {sig_val} 0 R >>")
    ap_n = b.add_stream("", b"(100.00) Tj")
    tx_field = b.add(f"<< /FT /Tx /V (999.00) /AP << /N {ap_n} 0 R >> >>")
    xfa_ds = b.add_stream(
        "",
        b'<!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]><datasets>&e;</datasets>',
    )
    extra = (
        f"/NeedsRendering true "
        f"/AcroForm << /Fields [{sig_field} 0 R {tx_field} 0 R] /XFA [(datasets) {xfa_ds} 0 R] >>"
    )
    trailing = b"\n99 0 obj << /Type /Pages >> endobj\n"
    return _single_page(b, extra_catalog=extra, trailing=trailing)


def trap_10_oversized_a1_and_tr3() -> bytes:
    b = PdfBuilder()
    _reserve(b)
    font = b.add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    sig_annot = b.add("<< /Type /Annot /Subtype /Widget /FT /Sig /Rect [50 50 250 120] >>")
    c = b.add_stream("", b"BT /F1 12 Tf 3 Tr 100 2000 Td (invisible_payload) Tj ET")
    return _single_page(
        b,
        mediabox="[0 0 1684 2384]",
        contents_id=c,
        resources=f"/Font << /F1 {font} 0 R >>",
        annots=[sig_annot],
    )


TRAPS = [
    ("01_flate_bomb.pdf", "dos_flate_bomb", trap_01_flate_bomb),
    ("02_xobject_cycle_dag.pdf", "dos_xobject_cycle", trap_02_xobject_cycle),
    ("03_jbig2_lossy_and_bomb.pdf", "jbig2_lossy_risk", trap_03_jbig2_lossy),
    ("04_ocmd_ve_hidden_layer.pdf", "ocmd_ve_and_bdc_isolation", trap_04_ocmd_ve),
    ("05_broken_tounicode_cmap.pdf", "broken_cmap_untrusted", trap_05_broken_cmap),
    ("06_vector_table_grid.pdf", "channel_a_vector_grid", trap_06_vector_table_grid),
    ("07_cad_vector_overflow_and_shx.pdf", "channel_a_overflow_and_shx", trap_07_cad_overflow_and_shx),
    ("08_attachments_and_external_ref.pdf", "four_channel_attachments", trap_08_attachments_and_ext_ref),
    ("09_sig_shadow_attack_acroform_xfa.pdf", "sig_acroform_xfa_xxe", trap_09_sig_shadow_acroform_xfa),
    ("10_oversized_a1_and_tr3_injection.pdf", "smart_dpi_tiling_and_tr3", trap_10_oversized_a1_and_tr3),
]


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    entries = []
    for filename, category, fn in TRAPS:
        data = fn()
        dest = OUT_DIR / filename
        dest.write_bytes(data)
        entries.append({
            "file": filename,
            "category": category,
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        })
    manifest = {
        "schema": "pdf-traps-manifest/1",
        "cohort": "synthetic",
        "excluded_from_evaluation": True,
        "count": len(entries),
        "traps": entries,
    }
    (OUT_DIR / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"generated {len(entries)} synthetic PDF traps in {OUT_DIR}")


if __name__ == "__main__":
    main()
