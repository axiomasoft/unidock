"""Two-branch RGB pipeline: Branch A (`CIELAB` evidence), Branch B (`MaxRGB` + NMF + BG + `NICK`)."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math

from PIL import Image, ImageFilter

from adapters.ocr.contracts.page import SealCandidate
from adapters.ocr.geometry.config import ColorPolicy, SealPolicy
from adapters.ocr.geometry.seals import SealPipeline

_COLOR_POLICY = ColorPolicy()
CHROMATIC_THRESHOLD = _COLOR_POLICY.chromatic_threshold
SEAL_AREA_TRIGGER_RATIO = _COLOR_POLICY.seal_area_trigger_ratio
NMF_DARK_BLUE_RATIO = _COLOR_POLICY.nmf_dark_blue_ratio
NICK_K_DEFAULT = _COLOR_POLICY.nick_k_default

_SRGB_LUT = [
    (i / 255.0) / 12.92 if (i / 255.0) <= 0.04045 else (((i / 255.0) + 0.055) / 1.055) ** 2.4
    for i in range(256)
]


@dataclass(frozen=True)
class BranchAResult:
    evidence_rgb_sha256: str
    chromatic_mask_ratio: float
    seal_detector_triggered: bool
    seal_candidates: tuple[SealCandidate, ...]
    mask_width: int
    mask_height: int
    mask_bytes: bytes

    def to_summary_dict(self) -> dict[str, object]:
        return {
            "evidence_rgb_sha256": self.evidence_rgb_sha256,
            "chromatic_mask_ratio": self.chromatic_mask_ratio,
            "seal_detector_triggered": self.seal_detector_triggered,
            "seals_count": len(self.seal_candidates),
        }


@dataclass(frozen=True)
class BranchBResult:
    ocr_gray: Image.Image
    stamp_suppressed: bool
    nmf_applied: bool
    bg_normalized: bool

    def to_summary_dict(self) -> dict[str, bool]:
        return {
            "stamp_suppressed": self.stamp_suppressed,
            "nmf_applied": self.nmf_applied,
            "bg_normalized": self.bg_normalized,
            "nick_lines_only": True,
        }


def _lab_f(t: float) -> float:
    return t ** (1.0 / 3.0) if t > 0.0088564516 else 7.787037 * t + 16.0 / 116.0


def rgb_to_cielab(r: int, g: int, b: int) -> tuple[float, float, float]:
    rl, gl, bl = _SRGB_LUT[r], _SRGB_LUT[g], _SRGB_LUT[b]
    x = (0.4124564 * rl + 0.3575761 * gl + 0.1804375 * bl) / 0.95047
    y = 0.2126729 * rl + 0.7151522 * gl + 0.0721750 * bl
    z = (0.0193339 * rl + 0.1191920 * gl + 0.9503041 * bl) / 1.08883
    fx, fy, fz = _lab_f(x), _lab_f(y), _lab_f(z)
    return 116.0 * fy - 16.0, 500.0 * (fx - fy), 200.0 * (fy - fz)


def _extract_seal_boxes(mask: bytes, w: int, h: int) -> tuple[SealCandidate, ...]:
    """Compatibility wrapper delegating to SealPipeline chromatic extraction + filter."""
    from adapters.ocr.geometry.seals import extract_chromatic_seals, filter_chromatic_seals

    return filter_chromatic_seals(extract_chromatic_seals(mask, w, h), mask, w, h)


def run_branch_a(
    image: Image.Image,
    *,
    layout_has_seal: bool = False,
    color_policy: ColorPolicy = _COLOR_POLICY,
    seal_policy: SealPolicy = SealPolicy(),
) -> BranchAResult:
    """Preserve immutable RGB evidence SHA-256 and run SealPipeline (CIELAB + monochrome)."""
    rgb = image.convert("RGB")
    raw = rgb.tobytes()
    digest = hashlib.sha256(raw).hexdigest()
    w, h = rgb.size
    n = w * h
    mask = bytearray(n)
    chromatic = 0
    for i in range(n):
        r, g, b = raw[i * 3], raw[i * 3 + 1], raw[i * 3 + 2]
        if max(r, g, b) - min(r, g, b) < color_policy.chroma_diff_min:
            continue
        _, a, lab_b = rgb_to_cielab(r, g, b)
        if math.hypot(a, lab_b) > color_policy.chromatic_threshold:
            mask[i] = 1
            chromatic += 1
    ratio = chromatic / n if n else 0.0
    triggered = ratio > color_policy.seal_area_trigger_ratio or layout_has_seal
    mask_bytes = bytes(mask)
    seals = SealPipeline(policy=seal_policy).detect(rgb, mask_bytes, chromatic_triggered=triggered)
    return BranchAResult(
        evidence_rgb_sha256=digest,
        chromatic_mask_ratio=ratio,
        seal_detector_triggered=triggered,
        seal_candidates=seals,
        mask_width=w,
        mask_height=h,
        mask_bytes=mask_bytes,
    )


def _nmf_dark_blue_ink(r: int, g: int, b: int) -> int:
    od_r = -math.log(max(r, 1) / 255.0)
    od_g = -math.log(max(g, 1) / 255.0)
    od_b = -math.log(max(b, 1) / 255.0)
    inv_s3 = 1.0 / math.sqrt(3.0)
    sn = math.sqrt(0.76 * 0.76 + 0.56 * 0.56 + 0.14 * 0.14)
    sx, sy, sz = 0.76 / sn, 0.56 / sn, 0.14 / sn
    a12 = inv_s3 * (sx + sy + sz)
    b1 = inv_s3 * (od_r + od_g + od_b)
    b2 = sx * od_r + sy * od_g + sz * od_b
    det = 1.0 - a12 * a12
    h_ink = max(0.0, (b1 - b2 * a12) / det) if det > 1e-6 else max(0.0, b1)
    return max(0, min(255, round(255.0 * math.exp(-h_ink * inv_s3))))


def _smooth_bg(gray: Image.Image) -> Image.Image:
    w, h = gray.size
    scale = 8 if max(w, h) > 640 else (4 if max(w, h) > 256 else 1)
    sw, sh = max(1, (w + scale - 1) // scale), max(1, (h + scale - 1) // scale)
    small = gray.resize((sw, sh), Image.Resampling.BOX) if scale > 1 else gray
    k = max(3, (35 // scale) | 1)
    if k % 2 == 0:
        k += 1
    closed = small.filter(ImageFilter.MaxFilter(k)).filter(ImageFilter.MinFilter(k))
    return closed.resize((w, h), Image.Resampling.BILINEAR) if scale > 1 else closed


def run_branch_b(image: Image.Image, branch_a: BranchAResult) -> BranchBResult:
    """Suppress colored stamps via Beer-Lambert `MaxRGB`, local NMF fallback, and soft `I_norm`."""
    rgb = image.convert("RGB")
    raw = rgb.tobytes()
    w, h = rgb.size
    n = w * h
    mask = branch_a.mask_bytes
    luma = bytearray(n)
    clean = bytearray(n)
    suppressed = False
    for i in range(n):
        r, g, b = raw[i * 3], raw[i * 3 + 1], raw[i * 3 + 2]
        y = (77 * r + 150 * g + 29 * b + 128) >> 8
        luma[i] = y
        if mask[i]:
            suppressed = True
            clean[i] = max(r, g, b)
        else:
            clean[i] = y
    bg_bytes = _smooth_bg(Image.frombytes("L", (w, h), bytes(luma))).tobytes()
    out = bytearray(n)
    nmf_used = False
    for i in range(n):
        bg_v = max(1, bg_bytes[i])
        val = clean[i]
        if mask[i] and val < NMF_DARK_BLUE_RATIO * bg_v:
            r, g, b = raw[i * 3], raw[i * 3 + 1], raw[i * 3 + 2]
            val = max(val, _nmf_dark_blue_ink(r, g, b))
            nmf_used = True
        norm = round(255.0 * val / bg_v)
        out[i] = 0 if norm < 0 else (255 if norm > 255 else norm)
    return BranchBResult(
        ocr_gray=Image.frombytes("L", (w, h), bytes(out)),
        stamp_suppressed=suppressed,
        nmf_applied=nmf_used,
        bg_normalized=True,
    )


def nick_binarize_lines_only(gray: Image.Image, *, window: int = 15, k: float = NICK_K_DEFAULT) -> Image.Image:
    """NICK local binarization (`k in [-0.2, -0.1]`) strictly for ruled lines, never for OCR."""
    luma = gray.convert("L")
    w, h = luma.size
    data = luma.tobytes()
    half = max(1, window // 2)
    k = max(-0.2, min(-0.1, k))
    stride = w + 1
    integ = [0.0] * (stride * (h + 1))
    integ2 = [0.0] * (stride * (h + 1))
    for y in range(h):
        rs = r2 = 0.0
        row = y * w
        cur = (y + 1) * stride
        prev = y * stride
        for x in range(w):
            v = data[row + x]
            rs += v
            r2 += v * v
            integ[cur + x + 1] = integ[prev + x + 1] + rs
            integ2[cur + x + 1] = integ2[prev + x + 1] + r2
    out = bytearray(w * h)
    for y in range(h):
        y0, y1 = max(0, y - half), min(h, y + half + 1)
        for x in range(w):
            x0, x1 = max(0, x - half), min(w, x + half + 1)
            npix = (x1 - x0) * (y1 - y0)
            s = integ[y1 * stride + x1] - integ[y0 * stride + x1] - integ[y1 * stride + x0] + integ[y0 * stride + x0]
            sq = integ2[y1 * stride + x1] - integ2[y0 * stride + x1] - integ2[y1 * stride + x0] + integ2[y0 * stride + x0]
            mean = s / npix
            var = max(0.0, (sq - mean * mean * npix) / npix)
            nick_term = math.sqrt(var + (mean * mean) / npix)
            thresh = min(mean + k * nick_term, 238.0)
            out[y * w + x] = 0 if data[y * w + x] < thresh else 255
    return Image.frombytes("L", (w, h), bytes(out))
