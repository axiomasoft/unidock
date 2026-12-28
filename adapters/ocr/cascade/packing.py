"""Blind-First EvidenceBundle packers: Contact-Sheet 3x3 (non-numeric SoM) & Two-Scale Same-Turn CPI."""

from __future__ import annotations

import hashlib
import io
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageDraw

from adapters.ocr.cascade.evidence import (
    MASK_GRAY_HEX,
    MAX_EVIDENCE_DPI,
    MAX_EVIDENCE_PNG_BYTES,
    MIN_EVIDENCE_DPI,
    EvidenceBundle,
    asymmetric_pad_box,
    detect_border_ink_contact,
    mask_numeric_boxes,
    pad_canvas_white,
    som_tag,
)

CONTACT_SHEET_WIDTH = 1104
CONTACT_SHEET_HEIGHT = 576
CONTACT_SHEET_SLOT_W = 320
CONTACT_SHEET_SLOT_H = 112
CONTACT_SHEET_MIN_GAP_PX = 48
CONTACT_SHEET_MAX_SLOTS = 9
CONTACT_SHEET_RECOMMENDED_MIN_SLOTS = 5
CONTACT_SHEET_MAX_CROP_WIDTH = 384

_MARGIN_X = 24
_GAP_X = 48  # 24 + 320 + 48 + 320 + 48 + 320 + 24 == 1104
_MARGIN_Y = 48
_GAP_Y = 72  # 48 + 112 + 72 + 112 + 72 + 112 + 48 == 576

TWO_SCALE_CONTEXT_SIZE = (1120, 280)
TWO_SCALE_DETAIL_SIZE = (320, 200)
TWO_SCALE_DETAIL_DPI = 400


@dataclass(frozen=True)
class ContactSheetItem:
    address: dict[str, Any]
    image: Image.Image
    glyph_height_px: float | None = None
    d_left_px: float | None = None
    d_right_px: float | None = None
    d_row_px: float | None = None
    grid_lines: dict[str, int] | None = None
    # Stored strictly in core memory; never serialized into EvidenceBundle wire packets.
    ocr_candidates: tuple[str, ...] = ()


def _encode_png(img: Image.Image, dpi: int) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG", dpi=(dpi, dpi))
    png = buf.getvalue()
    if len(png) > MAX_EVIDENCE_PNG_BYTES:
        raise ValueError("evidence png exceeds limit")
    return png


def _fit_without_upscale(img: Image.Image, max_w: int, max_h: int) -> Image.Image:
    """Fit `img` inside `(max_w, max_h)` using pure white canvas padding; never upscales."""
    rgb = img.convert("RGB")
    if rgb.width > max_w or rgb.height > max_h:
        ratio = min(max_w / rgb.width, max_h / rgb.height)
        nw = max(1, int(round(rgb.width * ratio)))
        nh = max(1, int(round(rgb.height * ratio)))
        rgb = rgb.resize((nw, nh), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (max_w, max_h), "#FFFFFF")
    canvas.paste(rgb, ((max_w - rgb.width) // 2, (max_h - rgb.height) // 2))
    return canvas


def pack_contact_sheet_3x3(
    items: Sequence[ContactSheetItem],
    *,
    dpi: int = 400,
    address_base: dict[str, Any] | None = None,
) -> tuple[EvidenceBundle | None, list[ContactSheetItem]]:
    """Pack up to 9 isolated crops into a 1104x576 Contact-Sheet with non-numeric SoM tags.

    Any item triggering `border_ink_contact` (3 px edge band before white padding) or wider
    than 384 px is excluded from the contact sheet and returned for forced `Two-Scale` routing.
    """
    if not (MIN_EVIDENCE_DPI <= dpi <= MAX_EVIDENCE_DPI):
        raise ValueError(f"evidence dpi must be in [{MIN_EVIDENCE_DPI}, {MAX_EVIDENCE_DPI}]")
    if not items:
        raise ValueError("empty_contact_sheet_items")
    if len(items) > CONTACT_SHEET_MAX_SLOTS:
        raise ValueError(f"contact_sheet_slot_limit_exceeded:{len(items)}>{CONTACT_SHEET_MAX_SLOTS}")

    accepted: list[ContactSheetItem] = []
    escalated_two_scale: list[ContactSheetItem] = []
    for item in items:
        if item.image.width > CONTACT_SHEET_MAX_CROP_WIDTH or detect_border_ink_contact(item.image):
            escalated_two_scale.append(item)
        else:
            accepted.append(item)

    if not accepted:
        return None, escalated_two_scale

    canvas = Image.new("RGB", (CONTACT_SHEET_WIDTH, CONTACT_SHEET_HEIGHT), "#FFFFFF")
    draw = ImageDraw.Draw(canvas)
    slot_map: dict[str, dict[str, Any]] = {}
    for idx, item in enumerate(accepted):
        row = idx // 3
        col = idx % 3
        x0 = _MARGIN_X + col * (CONTACT_SHEET_SLOT_W + _GAP_X)
        y0 = _MARGIN_Y + row * (CONTACT_SHEET_SLOT_H + _GAP_Y)
        tag = som_tag(idx)
        fitted = _fit_without_upscale(item.image, CONTACT_SHEET_SLOT_W, CONTACT_SHEET_SLOT_H)
        canvas.paste(fitted, (x0, y0))
        draw.rectangle(
            (x0 - 1, y0 - 1, x0 + CONTACT_SHEET_SLOT_W, y0 + CONTACT_SHEET_SLOT_H),
            outline="#334155",
            width=1,
        )
        draw.rectangle((x0, y0 - 18, x0 + 34, y0 - 2), fill="#FFFFFF", outline="#334155", width=1)
        draw.text((x0 + 6, y0 - 15), tag, fill="#111827")
        slot_map[tag] = {"address": item.address, "slot_idx": idx}

    png = _encode_png(canvas, dpi)
    bundle = EvidenceBundle.create(
        address=dict(address_base or {"mode": "contact_sheet_3x3_som"}),
        png_bytes=png,
        image_size=(CONTACT_SHEET_WIDTH, CONTACT_SHEET_HEIGHT),
        dpi=dpi,
        packing_mode="contact_sheet_3x3_som",
        slot_map=slot_map,
        border_ink_contact=False,
        media_resolutions=("high",),
    )
    return bundle, escalated_two_scale


def pack_two_scale_cpi(
    page_image: Image.Image,
    target_box: tuple[int, int, int, int],
    *,
    numeric_boxes: Sequence[tuple[int, int, int, int]] = (),
    context_box: tuple[int, int, int, int] | None = None,
    address: dict[str, Any],
    dpi: int = TWO_SCALE_DETAIL_DPI,
    glyph_height_px: float | None = None,
    d_left_px: float | None = None,
    d_right_px: float | None = None,
    d_row_px: float | None = None,
    grid_lines: dict[str, int] | None = None,
    header: str = "",
    footnotes: tuple[str, ...] = (),
    mask_fill: str = MASK_GRAY_HEX,
) -> EvidenceBundle:
    """Build a same-turn Two-Scale CPI bundle: #E5E7EB masked 1120x280 strip + 320x200 zoom."""
    if not (MIN_EVIDENCE_DPI <= dpi <= MAX_EVIDENCE_DPI):
        raise ValueError(f"evidence dpi must be in [{MIN_EVIDENCE_DPI}, {MAX_EVIDENCE_DPI}]")
    tx0, ty0, tx1, ty1 = (int(v) for v in target_box)
    if tx1 <= tx0 or ty1 <= ty0:
        raise ValueError("invalid_target_box")

    # 1. Context strip with physical #E5E7EB masking of all non-target numeric cells.
    masked_page = mask_numeric_boxes(page_image, numeric_boxes, target_box=target_box, fill=mask_fill)
    if context_box is not None:
        cx0, cy0, cx1, cy1 = (int(v) for v in context_box)
    else:
        cy0 = max(0, ty0 - max(80, (ty1 - ty0) * 2))
        cy1 = min(page_image.height, ty1 + max(40, ty1 - ty0))
        cx0 = 0
        cx1 = page_image.width
    cx0 = max(0, min(page_image.width - 1, cx0))
    cy0 = max(0, min(page_image.height - 1, cy0))
    cx1 = max(cx0 + 1, min(page_image.width, cx1))
    cy1 = max(cy0 + 1, min(page_image.height, cy1))
    strip = masked_page.crop((cx0, cy0, cx1, cy1))
    draw = ImageDraw.Draw(strip)
    draw.rectangle(
        (
            max(0, tx0 - cx0 - 2),
            max(0, ty0 - cy0 - 2),
            min(strip.width - 1, tx1 - cx0 + 2),
            min(strip.height - 1, ty1 - cy0 + 2),
        ),
        outline="#1D4ED8",
        width=2,
    )
    context_canvas = _fit_without_upscale(strip, TWO_SCALE_CONTEXT_SIZE[0], TWO_SCALE_CONTEXT_SIZE[1])
    context_png = _encode_png(context_canvas, dpi)

    # 2. Isolated detail zoom crop (320x200, asymmetric padding, border_ink_contact before pad).
    if glyph_height_px is not None:
        dx0, dy0, dx1, dy1 = asymmetric_pad_box(
            target_box,
            (page_image.width, page_image.height),
            glyph_height_px=glyph_height_px,
            d_left_px=d_left_px,
            d_right_px=d_right_px,
            d_row_px=d_row_px,
            grid_lines=grid_lines,
        )
    else:
        dx0 = max(0, tx0 - 16)
        dy0 = max(0, ty0 - 8)
        dx1 = min(page_image.width, tx1 + 12)
        dy1 = min(page_image.height, ty1 + 8)
    raw_detail = page_image.crop((dx0, dy0, dx1, dy1))
    contact = detect_border_ink_contact(raw_detail)
    detail_padded = pad_canvas_white(
        raw_detail,
        multiple=32,
        min_width=TWO_SCALE_DETAIL_SIZE[0],
        min_height=TWO_SCALE_DETAIL_SIZE[1],
    )
    detail_canvas = _fit_without_upscale(detail_padded, TWO_SCALE_DETAIL_SIZE[0], TWO_SCALE_DETAIL_SIZE[1])
    detail_png = _encode_png(detail_canvas, dpi)
    _ = hashlib.sha256(detail_png).hexdigest()

    tag = som_tag(0)
    return EvidenceBundle.create(
        address=dict(address),
        png_bytes=context_png,
        image_size=TWO_SCALE_CONTEXT_SIZE,
        dpi=dpi,
        header=header,
        footnotes=footnotes,
        extra_pngs=(detail_png,),
        packing_mode="two_scale_same_turn_cpi",
        slot_map={tag: {"address": dict(address), "slot_idx": 0}},
        border_ink_contact=contact,
        media_resolutions=("low", "high"),
    )
