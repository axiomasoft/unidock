"""Two-branch RGB pipeline: Branch A (`CIELAB` evidence), Branch B (`MaxRGB` + NMF + BG + `NICK`)."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math

from PIL import Image, ImageFilter

CHROMATIC_THRESHOLD = 18.0
SEAL_AREA_TRIGGER_RATIO = 0.002
NMF_DARK_BLUE_RATIO = 0.65
NICK_K_DEFAULT = -0.15

_SRGB_LUT = [
    (i / 255.0) / 12.92 if (i / 255.0) <= 0.04045 else (((i / 255.0) + 0.055) / 1.055) ** 2.4
    for i in range(256)
]


@dataclass(frozen=True)
class SealCandidate:
    bbox: tuple[int, int, int, int]
    chromatic_ratio: float
    confidence: float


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


def _merge_nearby_seals(boxes: list[SealCandidate], pad: int, w: int, h: int) -> list[SealCandidate]:
    """Merge overlapping or near-adjacent seal fragments into consolidated boxes."""
    if len(boxes) <= 1:
        return boxes
    merged = list(boxes)
    changed = True
    while changed:
        changed = False
        out: list[SealCandidate] = []
        used = [False] * len(merged)
        for i, a in enumerate(merged):
            if used[i]:
                continue
            x0, y0, x1, y1 = a.bbox
            pixels = a.chromatic_ratio * max(1, (x1 - x0) * (y1 - y0))
            conf = a.confidence
            used[i] = True
            for j in range(i + 1, len(merged)):
                if used[j]:
                    continue
                bx0, by0, bx1, by1 = merged[j].bbox
                if not (bx0 > x1 + pad or bx1 < x0 - pad or by0 > y1 + pad or by1 < y0 - pad):
                    x0, y0 = min(x0, bx0), min(y0, by0)
                    x1, y1 = max(x1, bx1), max(y1, by1)
                    pixels += merged[j].chromatic_ratio * max(1, (bx1 - bx0) * (by1 - by0))
                    conf = max(conf, merged[j].confidence)
                    used[j] = True
                    changed = True
            x0, y0 = max(0, x0), max(0, y0)
            x1, y1 = min(w, x1), min(h, y1)
            area = max(1, (x1 - x0) * (y1 - y0))
            cr = min(1.0, pixels / area)
            out.append(SealCandidate(bbox=(x0, y0, x1, y1), chromatic_ratio=cr, confidence=min(0.99, conf)))
        merged = out
    return merged


def _is_cursive_signature_candidate(mask: bytes, w: int, bbox: tuple[int, int, int, int]) -> bool:
    """Reject sparse blue handwritten cursive signatures by CC fragmentation vs real stamps."""
    x0, y0, x1, y1 = bbox
    bw, bh = max(1, x1 - x0), max(1, y1 - y0)
    vis = bytearray(bw * bh)
    comps: list[int] = []
    for yy in range(bh):
        src_row = (y0 + yy) * w + x0
        vis_row = yy * bw
        for xx in range(bw):
            if vis[vis_row + xx] or not mask[src_row + xx]:
                continue
            vis[vis_row + xx] = 1
            stack = [(xx, yy)]
            cnt = 0
            while stack:
                cx, cy = stack.pop()
                cnt += 1
                for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
                    if 0 <= nx < bw and 0 <= ny < bh:
                        ni = ny * bw + nx
                        if not vis[ni] and mask[(y0 + ny) * w + x0 + nx]:
                            vis[ni] = 1
                            stack.append((nx, ny))
            if cnt >= 3:
                comps.append(cnt)
    if not comps:
        return True
    total = sum(comps) or 1
    small_glyphs = sum(1 for c in comps if 4 <= c <= 200)
    max_cc_frac = max(comps) / total
    return small_glyphs < 18 or max_cc_frac > 0.78


def _extract_seal_boxes(mask: bytes, w: int, h: int) -> tuple[SealCandidate, ...]:
    step = max(1, max(w, h) // 160)
    gw = (w + step - 1) // step
    gh = (h + step - 1) // step
    grid = [0] * (gw * gh)
    for y in range(h):
        row = y * w
        gy = (y // step) * gw
        for x in range(w):
            if mask[row + x]:
                grid[gy + x // step] += 1
    # Suppress isolated chromatic speckles on full-resolution pages.
    min_cell_hits = max(2, (step * step) // 16) if step >= 4 else 1
    page_area = w * h
    min_pixels = max(12, int(page_area * 0.0003))
    min_side = max(8, int(min(w, h) * 0.025))
    visited = bytearray(gw * gh)
    out: list[SealCandidate] = []
    for sy in range(gh):
        for sx in range(gw):
            start = sy * gw + sx
            if visited[start] or grid[start] < min_cell_hits:
                continue
            visited[start] = 1
            stack = [(sx, sy)]
            min_x = max_x = sx
            min_y = max_y = sy
            total = 0
            while stack:
                cx, cy = stack.pop()
                total += grid[cy * gw + cx]
                if cx < min_x:
                    min_x = cx
                if cx > max_x:
                    max_x = cx
                if cy < min_y:
                    min_y = cy
                if cy > max_y:
                    max_y = cy
                for dy in (-1, 0, 1):
                    for dx in (-1, 0, 1):
                        nx, ny = cx + dx, cy + dy
                        if 0 <= nx < gw and 0 <= ny < gh:
                            ni = ny * gw + nx
                            if not visited[ni] and grid[ni] >= min_cell_hits:
                                visited[ni] = 1
                                stack.append((nx, ny))
            x0, y0 = min_x * step, min_y * step
            x1, y1 = min(w, (max_x + 1) * step), min(h, (max_y + 1) * step)
            bw, bh = x1 - x0, y1 - y0
            area = max(1, bw * bh)
            cr = min(1.0, total / area)
            if total >= min_pixels and bw >= min_side and bh >= min_side and cr >= 0.02:
                conf = min(0.99, 0.55 + 0.45 * min(cr, 0.6) / 0.6)
                out.append(SealCandidate(bbox=(x0, y0, x1, y1), chromatic_ratio=cr, confidence=conf))
    merged = _merge_nearby_seals(out, pad=max(4, step * 2), w=w, h=h)
    if min(w, h) >= 400:
        filtered: list[SealCandidate] = []
        for s in merged:
            bx0, by0, bx1, by1 = s.bbox
            bw, bh = max(1, bx1 - bx0), max(1, by1 - by0)
            aspect = max(bw / bh, bh / bw)
            if aspect > 2.6:
                continue
            if bw > 0.42 * w or bh > 0.42 * h:
                continue
            if s.chromatic_ratio < 0.035:
                continue
            # Reject sparse elongated cursive signatures (low fill + stretched bbox).
            if s.chromatic_ratio < 0.055 and aspect > 1.8:
                continue
            if s.chromatic_ratio < 0.14 and _is_cursive_signature_candidate(mask, w, s.bbox):
                continue
            filtered.append(s)
        merged = filtered
    return tuple(merged)


def run_branch_a(image: Image.Image, *, layout_has_seal: bool = False) -> BranchAResult:
    """Preserve immutable RGB evidence SHA-256 and extract CIELAB chromatic + monochrome circular seals."""
    rgb = image.convert("RGB")
    raw = rgb.tobytes()
    digest = hashlib.sha256(raw).hexdigest()
    w, h = rgb.size
    n = w * h
    mask = bytearray(n)
    chromatic = 0
    for i in range(n):
        r, g, b = raw[i * 3], raw[i * 3 + 1], raw[i * 3 + 2]
        if max(r, g, b) - min(r, g, b) < 14:
            continue
        _, a, lab_b = rgb_to_cielab(r, g, b)
        if math.hypot(a, lab_b) > CHROMATIC_THRESHOLD:
            mask[i] = 1
            chromatic += 1
    ratio = chromatic / n if n else 0.0
    triggered = ratio > SEAL_AREA_TRIGGER_RATIO or layout_has_seal
    seals = _extract_seal_boxes(bytes(mask), w, h) if triggered else ()
    if min(w, h) >= 400:
        from adapters.ocr.geometry.mono_seal import detect_monochrome_circular_seals

        mono_seals = detect_monochrome_circular_seals(
            rgb.convert("L"),
            exclude_boxes=[s.bbox for s in seals],
            seal_cls=SealCandidate,
        )
        if mono_seals:
            seals = (*seals, *mono_seals)
    return BranchAResult(
        evidence_rgb_sha256=digest,
        chromatic_mask_ratio=ratio,
        seal_detector_triggered=triggered,
        seal_candidates=seals,
        mask_width=w,
        mask_height=h,
        mask_bytes=bytes(mask),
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
