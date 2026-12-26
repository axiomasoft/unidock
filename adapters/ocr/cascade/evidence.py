"""Blind-First EvidenceBundle: bounded 300-400 DPI PNG crop + asymmetric padding + anti-anchoring."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import io
import json
import math
from typing import Any

from PIL import Image, ImageDraw

from adapters.providers.protocol import (
    AnchorLeakError,
    FORBIDDEN_KEYS,
    Packet,
    SOM_ALPHABET,
    assert_no_forbidden_keys,
    som_tag,
)

MIN_EVIDENCE_DPI = 300
MAX_EVIDENCE_DPI = 400
MAX_EVIDENCE_PNG_BYTES = 2 << 20
MASK_GRAY_HEX = "#E5E7EB"
MASK_GRAY_RGB = (229, 231, 235)
ALLOWED_PACKING_MODES = frozenset({"cell", "contact_sheet_3x3_som", "two_scale_same_turn_cpi"})
FORBIDDEN_NUMERIC_MODES = frozenset({"row", "strip", "full_page"})

__all__ = [
    "ALLOWED_PACKING_MODES",
    "AnchorLeakError",
    "EvidenceBundle",
    "FORBIDDEN_KEYS",
    "FORBIDDEN_NUMERIC_MODES",
    "MASK_GRAY_HEX",
    "MAX_EVIDENCE_DPI",
    "MAX_EVIDENCE_PNG_BYTES",
    "MIN_EVIDENCE_DPI",
    "SOM_ALPHABET",
    "assert_no_forbidden_keys",
    "asymmetric_pad_box",
    "crop_evidence_png",
    "crop_evidence_with_border_check",
    "detect_border_ink_contact",
    "is_packing_mode_allowed",
    "mask_numeric_boxes",
    "pad_canvas_white",
    "som_tag",
]


def is_packing_mode_allowed(mode: str, *, local_gpu_tsr_fallback: bool = False) -> bool:
    if mode in ALLOWED_PACKING_MODES:
        return True
    if mode == "full_page" and local_gpu_tsr_fallback:
        return True
    return False


def asymmetric_pad_box(
    box: tuple[int, int, int, int],
    page_size: tuple[int, int],
    *,
    glyph_height_px: float,
    d_left_px: float | None = None,
    d_right_px: float | None = None,
    d_row_px: float | None = None,
    grid_lines: dict[str, int] | None = None,
) -> tuple[int, int, int, int]:
    """Compute asymmetric crop box protecting minus signs while avoiding neighbor bleed.

    Delta_L = min(0.8 * h_g, 0.35 * d_left)
    Delta_R = min(0.6 * h_g, 0.35 * d_right)
    Delta_T = Delta_B = min(0.25 * h_g, 0.30 * d_row)
    Hard-clamps to at most 2 px past detected grid line centers when `grid_lines` is given.
    """
    if glyph_height_px <= 0 or not math.isfinite(glyph_height_px):
        raise ValueError("invalid_glyph_height_px")
    pw, ph = int(page_size[0]), int(page_size[1])
    x0, y0, x1, y1 = (int(v) for v in box)
    if x1 <= x0 or y1 <= y0:
        raise ValueError("invalid crop box")

    dl_cap = 0.8 * glyph_height_px
    dr_cap = 0.6 * glyph_height_px
    dv_cap = 0.25 * glyph_height_px
    dl = min(dl_cap, 0.35 * float(d_left_px)) if d_left_px is not None else dl_cap
    dr = min(dr_cap, 0.35 * float(d_right_px)) if d_right_px is not None else dr_cap
    dv = min(dv_cap, 0.30 * float(d_row_px)) if d_row_px is not None else dv_cap

    left = max(0, x0 - int(round(max(0.0, dl))))
    right = min(pw, x1 + int(round(max(0.0, dr))))
    top = max(0, y0 - int(round(max(0.0, dv))))
    bottom = min(ph, y1 + int(round(max(0.0, dv))))

    if grid_lines:
        if "left" in grid_lines:
            left = max(left, int(grid_lines["left"]) - 2)
        if "right" in grid_lines:
            right = min(right, int(grid_lines["right"]) + 2)
        if "top" in grid_lines:
            top = max(top, int(grid_lines["top"]) - 2)
        if "bottom" in grid_lines:
            bottom = min(bottom, int(grid_lines["bottom"]) + 2)

    left = max(0, min(pw - 1, left))
    top = max(0, min(ph - 1, top))
    right = max(left + 1, min(pw, right))
    bottom = max(top + 1, min(ph, bottom))
    return left, top, right, bottom


def detect_border_ink_contact(
    crop_img: Image.Image,
    *,
    strip_px: int = 3,
    dark_threshold: int = 180,
    min_dark_pixels: int = 3,
) -> bool:
    """Detect dark ink pixels in the 3 px left/right border band before white canvas padding."""
    gray = crop_img.convert("L")
    w, h = gray.size
    if w == 0 or h == 0:
        return False
    band = max(1, min(int(strip_px), w))
    pixels = gray.load()
    assert pixels is not None
    left_dark = 0
    for x in range(band):
        for y in range(h):
            if pixels[x, y] < dark_threshold:
                left_dark += 1
                if left_dark >= min_dark_pixels:
                    return True
    right_dark = 0
    for x in range(w - band, w):
        for y in range(h):
            if pixels[x, y] < dark_threshold:
                right_dark += 1
                if right_dark >= min_dark_pixels:
                    return True
    return False


def pad_canvas_white(
    img: Image.Image,
    *,
    multiple: int = 32,
    min_width: int = 224,
    min_height: int = 112,
) -> Image.Image:
    """Center `img` on a pure #FFFFFF canvas rounded up to multiples of `multiple`."""
    rgb = img.convert("RGB")
    target_w = max(int(min_width), int(math.ceil(rgb.width / multiple)) * multiple)
    target_h = max(int(min_height), int(math.ceil(rgb.height / multiple)) * multiple)
    if target_w == rgb.width and target_h == rgb.height:
        return rgb.copy()
    canvas = Image.new("RGB", (target_w, target_h), "#FFFFFF")
    off_x = (target_w - rgb.width) // 2
    off_y = (target_h - rgb.height) // 2
    canvas.paste(rgb, (off_x, off_y))
    return canvas


def mask_numeric_boxes(
    img: Image.Image,
    boxes: Sequence[tuple[int, int, int, int]],
    *,
    target_box: tuple[int, int, int, int] | None = None,
    fill: str = MASK_GRAY_HEX,
) -> Image.Image:
    """Fill every numeric box (except `target_box`) with neutral gray #E5E7EB."""
    out = img.convert("RGB").copy()
    draw = ImageDraw.Draw(out)
    t_norm = tuple(int(v) for v in target_box) if target_box is not None else None
    for box in boxes:
        b = tuple(int(v) for v in box)
        if t_norm is not None and b == t_norm:
            continue
        x0, y0, x1, y1 = b
        x0 = max(0, min(out.width, x0))
        y0 = max(0, min(out.height, y0))
        x1 = max(0, min(out.width, x1))
        y1 = max(0, min(out.height, y1))
        if x1 > x0 and y1 > y0:
            draw.rectangle((x0, y0, x1, y1), fill=fill)
    return out


def _encode_png(img: Image.Image, dpi: int) -> tuple[bytes, str]:
    buf = io.BytesIO()
    img.save(buf, format="PNG", dpi=(dpi, dpi))
    png = buf.getvalue()
    if len(png) > MAX_EVIDENCE_PNG_BYTES:
        raise ValueError("evidence png exceeds limit")
    return png, hashlib.sha256(png).hexdigest()


def crop_evidence_with_border_check(
    page_image: Image.Image,
    box: tuple[int, int, int, int],
    *,
    dpi: int = 300,
    pad: int = 16,
    glyph_height_px: float | None = None,
    d_left_px: float | None = None,
    d_right_px: float | None = None,
    d_row_px: float | None = None,
    grid_lines: dict[str, int] | None = None,
    canvas_multiple: int | None = None,
    min_canvas_size: tuple[int, int] | None = None,
) -> tuple[bytes, tuple[int, int], str, bool]:
    """Crop `box` at 300-400 DPI, check border ink contact before white padding, and encode PNG."""
    if not (MIN_EVIDENCE_DPI <= dpi <= MAX_EVIDENCE_DPI):
        raise ValueError(f"evidence dpi must be in [{MIN_EVIDENCE_DPI}, {MAX_EVIDENCE_DPI}]")
    if glyph_height_px is not None:
        left, top, right, bottom = asymmetric_pad_box(
            box,
            (page_image.width, page_image.height),
            glyph_height_px=glyph_height_px,
            d_left_px=d_left_px,
            d_right_px=d_right_px,
            d_row_px=d_row_px,
            grid_lines=grid_lines,
        )
    else:
        x0, y0, x1, y1 = (int(v) for v in box)
        if x1 <= x0 or y1 <= y0:
            raise ValueError("invalid crop box")
        left = max(0, x0 - pad)
        top = max(0, y0 - pad)
        right = min(page_image.width, x1 + pad)
        bottom = min(page_image.height, y1 + pad)
        if right <= left or bottom <= top:
            raise ValueError("crop outside page bounds")
    crop = page_image.crop((left, top, right, bottom))
    contact = detect_border_ink_contact(crop)
    if canvas_multiple is not None or min_canvas_size is not None:
        mult = canvas_multiple if canvas_multiple is not None else 32
        mw, mh = min_canvas_size if min_canvas_size is not None else (224, 112)
        crop = pad_canvas_white(crop, multiple=mult, min_width=mw, min_height=mh)
    png, digest = _encode_png(crop, dpi)
    return png, (crop.width, crop.height), digest, contact


def crop_evidence_png(
    page_image: Image.Image,
    box: tuple[int, int, int, int],
    *,
    dpi: int = 300,
    pad: int = 16,
    glyph_height_px: float | None = None,
    d_left_px: float | None = None,
    d_right_px: float | None = None,
    d_row_px: float | None = None,
    grid_lines: dict[str, int] | None = None,
    canvas_multiple: int | None = None,
    min_canvas_size: tuple[int, int] | None = None,
) -> tuple[bytes, tuple[int, int], str]:
    """Crop `box` with padding at 300-400 DPI and encode as a bounded PNG."""
    png, size, digest, _ = crop_evidence_with_border_check(
        page_image,
        box,
        dpi=dpi,
        pad=pad,
        glyph_height_px=glyph_height_px,
        d_left_px=d_left_px,
        d_right_px=d_right_px,
        d_row_px=d_row_px,
        grid_lines=grid_lines,
        canvas_multiple=canvas_multiple,
        min_canvas_size=min_canvas_size,
    )
    return png, size, digest


@dataclass(frozen=True)
class EvidenceBundle:
    bundle_id: str
    address: dict[str, Any]
    pdf_mpt: tuple[tuple[int, int], ...] | None
    dpi: int
    png_bytes: bytes
    png_sha: str
    image_size: tuple[int, int]
    header: str
    footnotes: tuple[str, ...]
    candidates: tuple[str, ...]
    conflict_card: dict[str, Any] | None = None
    neighbors: dict[str, str] | None = None
    extra_pngs: tuple[bytes, ...] = ()
    packing_mode: str = "cell"
    slot_map: dict[str, dict[str, Any]] | None = None
    border_ink_contact: bool = False
    media_resolutions: tuple[str, ...] = ()

    @classmethod
    def create(
        cls,
        *,
        address: dict[str, Any],
        png_bytes: bytes,
        image_size: tuple[int, int],
        dpi: int = 300,
        pdf_mpt=None,
        header: str = "",
        footnotes: tuple[str, ...] = (),
        candidates: tuple[str, ...] = (),
        conflict_card: dict[str, Any] | None = None,
        neighbors: dict[str, str] | None = None,
        extra_pngs: tuple[bytes, ...] = (),
        packing_mode: str = "cell",
        slot_map: dict[str, dict[str, Any]] | None = None,
        border_ink_contact: bool = False,
        media_resolutions: tuple[str, ...] = (),
    ) -> "EvidenceBundle":
        if not (MIN_EVIDENCE_DPI <= dpi <= MAX_EVIDENCE_DPI):
            raise ValueError(f"evidence dpi must be in [{MIN_EVIDENCE_DPI}, {MAX_EVIDENCE_DPI}]")
        if len(png_bytes) > MAX_EVIDENCE_PNG_BYTES:
            raise ValueError("evidence png exceeds limit")
        for extra in extra_pngs:
            if len(extra) > MAX_EVIDENCE_PNG_BYTES:
                raise ValueError("evidence extra png exceeds limit")
        png_sha = hashlib.sha256(png_bytes).hexdigest()
        extra_shas = [hashlib.sha256(b).hexdigest() for b in extra_pngs]
        mpt = tuple((int(p[0]), int(p[1])) for p in pdf_mpt) if pdf_mpt else None
        # Blind-First invariant: bundle_id excludes OCR candidates, conflict_card, and neighbors
        # so wire identity is byte-identical regardless of L1/L2 candidate mutations.
        key = json.dumps(
            dict(
                address=address,
                png_sha=png_sha,
                extra_png_shas=extra_shas,
                dpi=dpi,
                packing_mode=packing_mode,
                slot_map=slot_map,
            ),
            sort_keys=True,
            ensure_ascii=False,
        ).encode("utf-8")
        return cls(
            bundle_id=hashlib.sha256(key).hexdigest()[:20],
            address=address,
            pdf_mpt=mpt,
            dpi=dpi,
            png_bytes=png_bytes,
            png_sha=png_sha,
            image_size=(int(image_size[0]), int(image_size[1])),
            header=header,
            footnotes=tuple(footnotes),
            candidates=tuple(candidates),
            conflict_card=conflict_card,
            neighbors=dict(neighbors) if neighbors else None,
            extra_pngs=tuple(extra_pngs),
            packing_mode=packing_mode,
            slot_map=dict(slot_map) if slot_map else None,
            border_ink_contact=bool(border_ink_contact),
            media_resolutions=tuple(media_resolutions),
        )

    def to_metadata_dict(self) -> dict[str, Any]:
        """Internal core metadata dict (never sent directly to L3 wire)."""
        return dict(
            bundle_id=self.bundle_id,
            address=self.address,
            pdf_mpt=[list(p) for p in self.pdf_mpt] if self.pdf_mpt else None,
            dpi=self.dpi,
            png_sha=self.png_sha,
            png_bytes=len(self.png_bytes),
            extra_png_count=len(self.extra_pngs),
            image_size=list(self.image_size),
            packing_mode=self.packing_mode,
            border_ink_contact=self.border_ink_contact,
            media_resolutions=list(self.media_resolutions),
            slot_map=self.slot_map,
            header=self.header,
            footnotes=list(self.footnotes),
            candidates=list(self.candidates),
            conflict_card=self.conflict_card,
            neighbors=self.neighbors,
        )

    def to_provider_packet(
        self,
        targets: str | tuple[str, ...] = "value",
        *,
        response_mode: str = "targets",
        local_gpu_tsr_fallback: bool = False,
    ) -> Packet:
        """Build a strictly Blind-First wire Packet with zero OCR hints or neighbor totals."""
        if not is_packing_mode_allowed(self.packing_mode, local_gpu_tsr_fallback=local_gpu_tsr_fallback):
            raise ValueError(f"forbidden_packing_mode:{self.packing_mode}")
        names = (targets,) if isinstance(targets, str) else tuple(targets)
        context_keys: list[str] = []
        payload: dict[str, Any] = {
            "bundle_id": self.bundle_id,
            "address": self.address,
            "packing_mode": self.packing_mode,
            "blind_pixels_only": True,
            "max_retries": 0,
        }
        if self.slot_map:
            payload["slots"] = [
                {"slot_id": tag, "slot_idx": meta["slot_idx"]}
                for tag, meta in sorted(self.slot_map.items(), key=lambda kv: kv[1]["slot_idx"])
            ]
        if self.header:
            context_keys.append("header")
            payload["header"] = self.header
        if self.footnotes:
            context_keys.append("footnotes")
            payload["footnotes"] = list(self.footnotes)
        assert_no_forbidden_keys(payload, context_keys=context_keys)
        return Packet(
            targets=names,
            context=tuple(context_keys),
            text=json.dumps(payload, sort_keys=True, ensure_ascii=False),
            png=self.png_bytes,
            images=self.extra_pngs,
            media_resolutions=self.media_resolutions,
            response_mode=response_mode,
        )

    def to_artifact(self) -> Any:
        """Convert this Blind-First EvidenceBundle to a decoupled MediaArtifact."""
        from adapters.providers.models import ImageInput, MediaArtifact

        extras = tuple(
            ImageInput(png_bytes=raw, size=self.image_size, dpi=self.dpi, label=f"extra_{i}")
            for i, raw in enumerate(self.extra_pngs, 1)
        )
        return MediaArtifact.from_image_bytes(
            self.png_bytes,
            size=self.image_size,
            address=self.address,
            dpi=self.dpi,
            packing_mode=self.packing_mode,
            extra_images=extras,
            slot_map=self.slot_map,
            header=self.header,
            footnotes=self.footnotes,
            artifact_id=self.bundle_id,
        )
