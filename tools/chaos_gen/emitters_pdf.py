"""Pure-Python adversarial PDF 1.7 emitter with optional external backend probes."""

from __future__ import annotations

import importlib.util
import io
import shutil
import zlib
from typing import Any

from tools.chaos_gen.axes import AxisVector
from tools.chaos_gen.ir import DocIR, PageIR
from tools.chaos_gen.warp import MPT_PER_PT, WarpParams, render_and_warp_scan_page


def probe_pdf_backends() -> dict[str, bool]:
    """Probe availability of optional external PDF/scan tooling without failing."""
    return {
        "typst": shutil.which("typst") is not None,
        "gs": shutil.which("gs") is not None,
        "pikepdf": importlib.util.find_spec("pikepdf") is not None,
        "fitz": importlib.util.find_spec("fitz") is not None,
        "augraphy": importlib.util.find_spec("augraphy") is not None,
        "pillow_native": importlib.util.find_spec("PIL") is not None,
    }


def _pdf_escape(text: str) -> bytes:
    ascii_text = text.encode("latin-1", errors="replace").decode("latin-1")
    return ascii_text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)").encode("latin-1")


def _active_traps(trap_mode: str) -> set[str]:
    if trap_mode == "all_traps":
        return {"broken_tounicode", "invisible_tr3", "ocg_ocmd", "white_overlay", "form_xobject"}
    if trap_mode == "none":
        return set()
    return {trap_mode}


def _build_content_stream(page_ir: PageIR, traps: set[str], has_image: bool) -> bytes:
    w_pt = page_ir.width_mpt / MPT_PER_PT
    h_pt = page_ir.height_mpt / MPT_PER_PT
    parts: list[bytes] = []

    if has_image:
        parts.append(f"q {w_pt:.2f} 0 0 {h_pt:.2f} 0 0 cm /Im1 Do Q\n".encode("ascii"))

    for block in page_ir.blocks:
        bx0, by0, bx1, by1 = (v / MPT_PER_PT for v in block.bbox_mpt)
        pdf_y = max(4.0, h_pt - by1)
        esc = _pdf_escape(block.text[:120])
        if block.visibility == "ocg_off" or ("ocg_ocmd" in traps and block.role == "sidebar"):
            parts.append(b"/OC /OC1 BDC\n")
            parts.append(f"BT /F1 9 Tf {bx0:.2f} {pdf_y:.2f} Td (".encode("ascii") + esc + b") Tj ET\n")
            parts.append(b"EMC\n")
        else:
            parts.append(f"BT /F1 9 Tf {bx0:.2f} {pdf_y:.2f} Td (".encode("ascii") + esc + b") Tj ET\n")

    if "invisible_tr3" in traps:
        parts.append(b"BT /F1 8 Tf 3 Tr 10 10 Td (SHADOW_INVISIBLE_LAYER) Tj 0 Tr ET\n")

    if "white_overlay" in traps:
        parts.append(b"q 1 1 1 rg 20 20 80 14 re f Q\n")

    if "form_xobject" in traps:
        parts.append(b"q /Fm1 Do Q\n")

    return b"".join(parts)


def _build_scan_image_obj(
    page_ir: PageIR,
    warp_params: WarpParams,
    scan_degradation: str,
    seed: int,
) -> bytes:
    img_bytes = render_and_warp_scan_page(page_ir, warp_params, scan_degradation, seed, dpi=48)
    is_jpeg = img_bytes.startswith(b"\xff\xd8")
    filt = "/DCTDecode" if is_jpeg else "/FlateDecode"
    w_px = max(64, int(round(warp_params.width_pt * 48 / 72.0)))
    h_px = max(64, int(round(warp_params.height_pt * 48 / 72.0)))
    if is_jpeg:
        img_payload = img_bytes
    else:
        from PIL import Image

        with Image.open(io.BytesIO(img_bytes)) as im:
            rgb = im.convert("RGB")
            w_px, h_px = rgb.size
            img_payload = zlib.compress(rgb.tobytes(), level=6)
    return (
        f"<< /Type /XObject /Subtype /Image /Width {w_px} /Height {h_px} "
        f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter {filt} /Length {len(img_payload)} >>\nstream\n".encode(
            "ascii"
        )
        + img_payload
        + b"\nendstream"
    )


def _serialize_pdf_objects(objects: list[bytes], catalog_id: int) -> bytes:
    out = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = [0]
    for idx, body in enumerate(objects, 1):
        offsets.append(len(out))
        out.extend(f"{idx} 0 obj\n".encode("ascii"))
        out.extend(body)
        out.extend(b"\nendobj\n")
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "ascii"
        )
    )
    return bytes(out)


def _append_pages(
    objects: list[bytes],
    doc_ir: DocIR,
    *,
    pages_id: int,
    font_id: int,
    traps: set[str],
    is_scan_mode: bool,
    cached_image_id: int | None,
    form_id: int | None,
    ocmd_id: int | None,
) -> list[int]:
    page_ids: list[int] = []
    prop_dict = f" /Properties << /OC1 {ocmd_id} 0 R >>" if ocmd_id is not None else ""
    for p_ir in doc_ir.pages:
        has_img = cached_image_id is not None and (is_scan_mode or p_ir.page == 1)
        content = _build_content_stream(p_ir, traps, has_img)
        objects.append(f"<< /Length {len(content)} >>\nstream\n".encode("ascii") + content + b"endstream")
        content_id = len(objects)
        xobjs = ([f"/Im1 {cached_image_id} 0 R"] if has_img else []) + ([f"/Fm1 {form_id} 0 R"] if form_id else [])
        xobj_dict = f" /XObject << {' '.join(xobjs)} >>" if xobjs else ""
        w_pt, h_pt = p_ir.width_mpt / MPT_PER_PT, p_ir.height_mpt / MPT_PER_PT
        objects.append(
            (
                f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 {w_pt:.2f} {h_pt:.2f}] "
                f"/Resources << /Font << /F1 {font_id} 0 R >>{xobj_dict}{prop_dict} >> "
                f"/Contents {content_id} 0 R >>"
            ).encode("ascii")
        )
        page_ids.append(len(objects))
    return page_ids


def emit_pdf_bytes(
    doc_ir: DocIR,
    axis_vec: AxisVector,
    warp_params: WarpParams,
    seed: int,
    *,
    embed_scan_images: bool | None = None,
) -> bytes:
    """Emit a structurally valid PDF 1.7 document with optional adversarial traps."""
    traps = _active_traps(axis_vec.pdf_adversarial_traps)
    is_scan_mode = axis_vec.format_family == "pdf_scan"
    if embed_scan_images is None:
        embed_scan_images = is_scan_mode or axis_vec.format_family == "pdf_mixed"

    objects: list[bytes] = [b"", b""]  # 1=catalog, 2=pages
    catalog_id, pages_id = 1, 2

    tounicode_id: int | None = None
    if "broken_tounicode" in traps:
        cmap = (
            b"/CIDInit /ProcSet findresource begin\n12 dict begin begincmap\n"
            b"/CMapName /BrokenToUnicode def\n1 begincodespacerange <00> <FF> endcodespacerange\n"
            b"1 beginbfchar <30> <0039> endbfchar\n"
            b"endcmap CMapName currentdict /CMap defineresource pop end end\n"
        )
        objects.append(f"<< /Length {len(cmap)} >>\nstream\n".encode("ascii") + cmap + b"endstream")
        tounicode_id = len(objects)

    font_extra = f" /ToUnicode {tounicode_id} 0 R" if tounicode_id is not None else ""
    objects.append(f"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica{font_extra} >>".encode("ascii"))
    font_id = len(objects)

    ocg_id = ocmd_id = None
    if "ocg_ocmd" in traps or any(b.visibility == "ocg_off" for p in doc_ir.pages for b in p.blocks):
        objects.append(b"<< /Type /OCG /Name (HiddenTrapLayer) >>")
        ocg_id = len(objects)
        objects.append(f"<< /Type /OCMD /OCGs [{ocg_id} 0 R] /P /AllOff >>".encode("ascii"))
        ocmd_id = len(objects)

    form_id: int | None = None
    if "form_xobject" in traps:
        fm_stream = b"BT /F1 8 Tf 36 36 Td (FORM_XOBJECT_NODE) Tj ET\n"
        objects.append(
            f"<< /Type /XObject /Subtype /Form /BBox [0 0 200 60] /Resources << /Font << /F1 {font_id} 0 R >> >> /Length {len(fm_stream)} >>\nstream\n".encode(
                "ascii"
            )
            + fm_stream
            + b"endstream"
        )
        form_id = len(objects)

    cached_image_id: int | None = None
    if embed_scan_images and doc_ir.pages:
        objects.append(_build_scan_image_obj(doc_ir.pages[0], warp_params, axis_vec.scan_degradation, seed))
        cached_image_id = len(objects)

    page_ids = _append_pages(
        objects,
        doc_ir,
        pages_id=pages_id,
        font_id=font_id,
        traps=traps,
        is_scan_mode=is_scan_mode,
        cached_image_id=cached_image_id,
        form_id=form_id,
        ocmd_id=ocmd_id,
    )
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[pages_id - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii")
    oc_props = f" /OCProperties << /OCGs [{ocg_id} 0 R] /D << /OFF [{ocg_id} 0 R] >> >>" if ocg_id else ""
    objects[catalog_id - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R{oc_props} >>".encode("ascii")
    return _serialize_pdf_objects(objects, catalog_id)


def summarize_pdf_structure(pdf_bytes: bytes) -> dict[str, Any]:
    """Quick structural summary for verification without external PDF parsers."""
    return {
        "is_pdf17": pdf_bytes.startswith(b"%PDF-1.7"),
        "has_eof": b"%%EOF" in pdf_bytes[-64:],
        "has_tounicode": b"/ToUnicode" in pdf_bytes,
        "has_tr3": b"3 Tr" in pdf_bytes,
        "has_ocg": b"/OCG" in pdf_bytes,
        "has_ocmd": b"/OCMD" in pdf_bytes,
        "has_white_overlay": b"1 1 1 rg" in pdf_bytes,
        "has_form_xobject": b"/Subtype /Form" in pdf_bytes,
        "has_image_xobject": b"/Subtype /Image" in pdf_bytes,
        "byte_size": len(pdf_bytes),
    }
