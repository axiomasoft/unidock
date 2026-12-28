"""Provider-owned media preparation enforcing each profile's InputLimits."""

from __future__ import annotations

import hashlib
import io
import math
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from adapters.providers.models import ImageInput, InputLimits, MediaArtifact
from adapters.providers.tasks import TaskSpec

if TYPE_CHECKING:
    from PIL import Image

PdfRasterizer = Callable[[Path, int, int], Any]


@dataclass(frozen=True)
class PreparedMedia:
    image_bytes_list: tuple[bytes, ...]
    image_sizes: tuple[tuple[int, int], ...]
    pdf_path: Path | None
    dpi: int
    input_sha256: str


def _default_rasterizer(pdf_path: Path, page_no: int, dpi: int) -> Image.Image:
    from adapters.ocr.engines import worker

    return worker.rasterize(pdf_path, page_no, dpi)


def _encode_png(im: Any) -> bytes:
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _fit_image(img: ImageInput, limits: InputLimits) -> tuple[bytes, tuple[int, int], int]:
    from PIL import Image

    w, h = img.size
    pixels = w * h
    # Fast-path no-op: keep exact original bytes & SHA-256 when within limits.
    if pixels <= limits.max_image_pixels and len(img.png_bytes) <= limits.max_image_bytes:
        return img.png_bytes, img.size, img.dpi

    with Image.open(io.BytesIO(img.png_bytes)) as opened:
        rgb = opened.convert("RGB")
        scale = min(1.0, math.sqrt(limits.max_image_pixels / max(1, rgb.width * rgb.height)))
        if scale < 1.0:
            new_size = (max(1, round(rgb.width * scale)), max(1, round(rgb.height * scale)))
            rgb = rgb.resize(new_size, Image.Resampling.LANCZOS)
        png_bytes = _encode_png(rgb)
        if len(png_bytes) <= limits.max_image_bytes:
            return png_bytes, rgb.size, min(img.dpi, limits.max_dpi)
        # Progressive deterministic downscale if PNG bytes still exceed limit.
        for factor in (0.85, 0.70, 0.55, 0.40):
            cand_size = (max(1, round(rgb.width * factor)), max(1, round(rgb.height * factor)))
            cand = rgb.resize(cand_size, Image.Resampling.LANCZOS)
            png_bytes = _encode_png(cand)
            if len(png_bytes) <= limits.max_image_bytes:
                return png_bytes, cand.size, max(72, min(img.dpi, limits.max_dpi))
        raise ValueError("input_too_large")


def _rasterize_pdf_page(
    pdf_path: Path,
    page_no: int,
    limits: InputLimits,
    rasterizer: PdfRasterizer,
) -> tuple[bytes, tuple[int, int], int]:
    thumb = rasterizer(pdf_path, page_no, 72)
    tw, th = max(1, thumb.width), max(1, thumb.height)
    limit_dpi = math.floor(72 * math.sqrt(limits.max_image_pixels / ((tw + 1) * (th + 1))))
    render_dpi = max(72, min(limits.max_dpi, limit_dpi))
    im = rasterizer(pdf_path, page_no, render_dpi).convert("RGB")
    raw = _encode_png(im)
    img_in = ImageInput(png_bytes=raw, size=im.size, dpi=render_dpi)
    return _fit_image(img_in, limits)


def _compute_input_sha(
    images: tuple[bytes, ...],
    pdf_path: Path | None,
    rendered_prompt: str,
    schema_sha: str,
) -> str:
    h = hashlib.sha256()
    for b in images:
        h.update(hashlib.sha256(b).digest())
    if pdf_path is not None and pdf_path.is_file():
        h.update(hashlib.sha256(pdf_path.read_bytes()).digest())
    h.update(rendered_prompt.encode("utf-8"))
    h.update(schema_sha.encode("utf-8"))
    return h.hexdigest()


def prepare_media(
    artifact: MediaArtifact,
    limits: InputLimits,
    *,
    task_spec: TaskSpec,
    rendered_prompt: str = "",
    schema_sha: str = "",
    pdf_rasterizer: PdfRasterizer | None = None,
) -> PreparedMedia:
    """Validate packing mode and adapt MediaArtifact strictly to a profile's InputLimits."""
    if artifact.packing_mode not in task_spec.allowed_packing_modes:
        raise ValueError(f"forbidden_packing_mode:{artifact.packing_mode}")

    if artifact.pdf_page is not None:
        pinfo = artifact.pdf_page
        if limits.supports_direct_pdf:
            pdf_bytes = pinfo.pdf_path.read_bytes()
            if len(pdf_bytes) > limits.max_image_bytes:
                raise ValueError("input_too_large")
            digest = _compute_input_sha((), pinfo.pdf_path, rendered_prompt, schema_sha)
            return PreparedMedia((), (), pinfo.pdf_path, limits.max_dpi, digest)
        rast = pdf_rasterizer if pdf_rasterizer is not None else _default_rasterizer
        raw, size, dpi = _rasterize_pdf_page(pinfo.pdf_path, pinfo.page_no, limits, rast)
        digest = _compute_input_sha((raw,), None, rendered_prompt, schema_sha)
        return PreparedMedia((raw,), (size,), None, dpi, digest)

    if len(artifact.images) > 1 and not limits.supports_multi_image:
        raise ValueError("multi_image_unsupported")

    out_bytes: list[bytes] = []
    out_sizes: list[tuple[int, int]] = []
    out_dpi = 0
    for img in artifact.images:
        raw, size, dpi = _fit_image(img, limits)
        out_bytes.append(raw)
        out_sizes.append(size)
        out_dpi = max(out_dpi, dpi)
    digest = _compute_input_sha(tuple(out_bytes), None, rendered_prompt, schema_sha)
    return PreparedMedia(tuple(out_bytes), tuple(out_sizes), None, out_dpi or limits.max_dpi, digest)


def artifact_metadata(artifact: MediaArtifact, targets: tuple[str, ...]) -> dict[str, Any]:
    """Build Blind-First task metadata dict safe to write into task.json."""
    meta: dict[str, Any] = {
        "artifact_id": artifact.artifact_id,
        "address": dict(artifact.address),
        "packing_mode": artifact.packing_mode,
        "targets": list(targets),
        "blind_pixels_only": True,
        "max_retries": 0,
    }
    if artifact.slot_map:
        meta["slots"] = [
            {"slot_id": tag, "slot_idx": item["slot_idx"]}
            for tag, item in sorted(artifact.slot_map.items(), key=lambda kv: kv[1]["slot_idx"])
        ]
    if artifact.header:
        meta["header"] = artifact.header
    if artifact.footnotes:
        meta["footnotes"] = list(artifact.footnotes)
    return meta
