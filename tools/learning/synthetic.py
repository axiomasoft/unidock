"""Domain-neutral synthetic cell generator, font alphabet CI gate, and degradation pipeline."""

from __future__ import annotations

import random
import struct
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from adapters.ocr.engines.critic_v2 import CRITIC_IMAGE_HEIGHT, CRITIC_IMAGE_WIDTH, DEFECT_HEAD_NAMES

REQUIRED_ALPHABET = "АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯабвгдеёжзийклмнопрстуфхцчшщъыьэюя0123456789−–—-,.×²³№%∅±°"
FORBIDDEN_FONT_PATTERNS: tuple[str, ...] = ("osifont",)
ALLOWED_FONT_LICENSES = frozenset(
    {
        "OFL-1.1",
        "Apache-2.0",
        "MIT",
        "Liberation",
        "DejaVu",
        "Bitstream-Vera",
        "UFL",
        "URW-AFPL-Free",
    }
)
INK_BLEED_MIN = 0.1
INK_BLEED_MAX = 0.3

# Strictly domain-neutral generic tabular labels (zero business/domain lexicon).
NEUTRAL_LABELS: tuple[str, ...] = (
    "Таблица",
    "Строка",
    "Значение",
    "Показатель",
    "Итог",
    "Код",
    "Раздел",
    "Параметр",
    "Номер",
    "Единица",
)


def extract_font_codepoints(font_path: Path | str) -> set[int]:
    """Parse TrueType/OpenType `cmap` subtables (format 4 & 12) in pure Python."""
    path = Path(font_path)
    data = path.read_bytes()
    if len(data) < 12 or data[:4] not in (b"\x00\x01\x00\x00", b"OTTO", b"true"):
        return set()
    num_tables = struct.unpack(">H", data[4:6])[0]
    cmap_off: int | None = None
    for i in range(num_tables):
        off = 12 + i * 16
        if off + 16 > len(data):
            break
        if data[off : off + 4] == b"cmap":
            cmap_off = struct.unpack(">I", data[off + 8 : off + 12])[0]
            break
    if cmap_off is None or cmap_off + 4 > len(data):
        return set()
    num_sub = struct.unpack(">H", data[cmap_off + 2 : cmap_off + 4])[0]
    codepoints: set[int] = set()
    for i in range(num_sub):
        so = cmap_off + 4 + i * 8
        if so + 8 > len(data):
            break
        _plat, _enc, rel = struct.unpack(">HHI", data[so : so + 8])
        t = cmap_off + rel
        if t + 2 > len(data):
            continue
        fmt = struct.unpack(">H", data[t : t + 2])[0]
        if fmt == 4 and t + 14 <= len(data):
            seg_count_x2 = struct.unpack(">H", data[t + 6 : t + 8])[0]
            seg_count = seg_count_x2 // 2
            end_off = t + 14
            start_off = end_off + seg_count_x2 + 2
            if start_off + seg_count_x2 > len(data):
                continue
            end_codes = struct.unpack(f">{seg_count}H", data[end_off : end_off + seg_count_x2])
            start_codes = struct.unpack(f">{seg_count}H", data[start_off : start_off + seg_count_x2])
            for s, e in zip(start_codes, end_codes, strict=False):
                if s != 0xFFFF and s <= e:
                    codepoints.update(range(s, e + 1))
        elif fmt == 12 and t + 16 <= len(data):
            n_groups = struct.unpack(">I", data[t + 12 : t + 16])[0]
            for g in range(n_groups):
                go = t + 16 + g * 12
                if go + 12 > len(data):
                    break
                s, e, _gid = struct.unpack(">III", data[go : go + 12])
                if s <= e and s <= 0x3000:
                    codepoints.update(range(s, min(e, 0x3000) + 1))
    return codepoints


@dataclass(frozen=True)
class FontAlphabetReport:
    passed: bool
    font_path: str
    missing_chars: str
    forbidden_reason: str | None
    license_id: str


def verify_font_alphabet(
    font_path: Path | str,
    *,
    license_id: str = "OFL-1.1",
    required_alphabet: str = REQUIRED_ALPHABET,
) -> FontAlphabetReport:
    """CI gate verifying font license (excluding `osifont`) and full required alphabet coverage."""
    path = Path(font_path)
    low_name = path.name.casefold()
    for pat in FORBIDDEN_FONT_PATTERNS:
        if pat in low_name:
            return FontAlphabetReport(False, str(path), "", f"forbidden_font:{pat}", license_id)
    if license_id not in ALLOWED_FONT_LICENSES:
        return FontAlphabetReport(False, str(path), "", f"forbidden_font_license:{license_id}", license_id)
    if not path.is_file():
        return FontAlphabetReport(False, str(path), required_alphabet, "font_file_missing", license_id)
    cps = extract_font_codepoints(path)
    missing = "".join(ch for ch in required_alphabet if ord(ch) not in cps)
    reason = f"missing_glyphs:{len(missing)}" if missing else None
    return FontAlphabetReport(not missing, str(path), missing, reason, license_id)


def discover_safe_fonts(
    search_dirs: Sequence[Path] = (Path("/usr/share/fonts"),),
    *,
    limit: int = 16,
) -> list[Path]:
    """Discover host TTF/OTF fonts passing `verify_font_alphabet` (excluding `osifont`)."""
    safe: list[Path] = []
    for base in search_dirs:
        if not base.is_dir():
            continue
        for candidate in sorted(base.rglob("*")):
            if candidate.suffix.lower() not in (".ttf", ".otf"):
                continue
            if verify_font_alphabet(candidate).passed:
                safe.append(candidate)
                if len(safe) >= limit:
                    return safe
    return safe


def build_typst_render_command(typst_src: Path | str, out_png: Path | str, *, ppi: int = 300) -> list[str]:
    """Build offline `typst compile` command for high-precision table/cell synthetic renders."""
    return ["typst", "compile", "--ppi", str(int(ppi)), str(typst_src), str(out_png)]


def clamp_ink_bleed_intensity(intensity: float) -> float:
    """Clamp Augraphy-compatible `InkBleed` intensity strictly into `[0.1, 0.3]`."""
    val = float(intensity)
    if val < INK_BLEED_MIN or val > INK_BLEED_MAX:
        raise ValueError(f"ink_bleed_out_of_range:{val}")
    return val


@dataclass(frozen=True)
class SyntheticDegradationPolicy:
    """Generic scanner, lighting, border, and multi-aspect layout parameters (zero domain data)."""

    paper_luma_min: int = 238
    paper_luma_max: int = 255
    paper_tint_jitter: int = 5
    bg_gradient_prob: float = 0.40
    bg_gradient_max_delta: int = 18
    noise_prob: float = 0.50
    noise_sigma: float = 10.0
    ink_luma_min: int = 0
    ink_luma_max: int = 25
    border_prob: float = 0.72
    partial_border_prob: float = 0.45
    multiline_prob: float = 0.55
    tight_crop_prob: float = 0.78
    shaded_cell_prob: float = 0.05
    shaded_luma_min: int = 195
    shaded_luma_max: int = 235
    stroke_thick_prob: float = 0.65
    sharpen_prob: float = 0.85
    heavy_blur_prob: float = 0.04
    sharpen_percent_max: int = 260
    high_contrast_edge_prob: float = 0.28


def _clamp_u8(val: float) -> int:
    return 0 if val < 0 else (255 if val > 255 else int(round(val)))


def _make_paper_canvas(
    width: int,
    height: int,
    rng: random.Random,
    policy: SyntheticDegradationPolicy,
) -> Image.Image:
    if rng.random() < policy.shaded_cell_prob:
        base = rng.randint(policy.shaded_luma_min, policy.shaded_luma_max)
    else:
        base = rng.randint(policy.paper_luma_min, policy.paper_luma_max)
    tj = policy.paper_tint_jitter
    r0 = _clamp_u8(base + rng.randint(-tj, tj))
    g0 = _clamp_u8(base + rng.randint(-tj, tj))
    b0 = _clamp_u8(base + rng.randint(-tj, tj))
    if rng.random() >= policy.bg_gradient_prob:
        return Image.new("RGB", (width, height), (r0, g0, b0))
    dx = rng.randint(-policy.bg_gradient_max_delta, policy.bg_gradient_max_delta)
    dy = rng.randint(-policy.bg_gradient_max_delta, policy.bg_gradient_max_delta)
    buf = bytearray(width * height * 3)
    w_den = max(1, width - 1)
    h_den = max(1, height - 1)
    for y in range(height):
        gy = dy * (y / h_den)
        row_off = y * width * 3
        for x in range(width):
            delta = dx * (x / w_den) + gy
            i = row_off + x * 3
            buf[i] = _clamp_u8(r0 + delta)
            buf[i + 1] = _clamp_u8(g0 + delta)
            buf[i + 2] = _clamp_u8(b0 + delta)
    return Image.frombytes("RGB", (width, height), bytes(buf))


def _draw_cell_borders(
    draw: ImageDraw.ImageDraw,
    width: int,
    height: int,
    rng: random.Random,
    policy: SyntheticDegradationPolicy,
) -> None:
    if rng.random() >= policy.border_prob:
        return
    b_tone = rng.randint(45, 165)
    col = (b_tone, b_tone, b_tone)
    bw = rng.choice((1, 1, 2))
    if rng.random() >= policy.partial_border_prob:
        draw.rectangle((0, 0, width - 1, height - 1), outline=col, width=bw)
        return
    for side in ("top", "bottom", "left", "right"):
        if rng.random() >= 0.55:
            continue
        if side == "top":
            draw.line((0, 0, width - 1, 0), fill=col, width=bw)
        elif side == "bottom":
            draw.line((0, height - 1, width - 1, height - 1), fill=col, width=bw)
        elif side == "left":
            draw.line((0, 0, 0, height - 1), fill=col, width=bw)
        else:
            draw.line((width - 1, 0, width - 1, height - 1), fill=col, width=bw)


def _apply_scan_noise(
    image: Image.Image,
    rng: random.Random,
    policy: SyntheticDegradationPolicy,
) -> Image.Image:
    if rng.random() >= policy.noise_prob or policy.noise_sigma <= 0.0:
        return image
    sigma = rng.uniform(policy.noise_sigma * 0.4, policy.noise_sigma)
    raw = bytearray(image.tobytes())
    # Deterministic per-channel Gaussian grain sampled from self.rng only.
    for i in range(0, len(raw), 3):
        n = rng.gauss(0.0, sigma)
        raw[i] = _clamp_u8(raw[i] + n)
        raw[i + 1] = _clamp_u8(raw[i + 1] + n)
        raw[i + 2] = _clamp_u8(raw[i + 2] + n)
    return Image.frombytes("RGB", image.size, bytes(raw))


_DEFAULT_DEGRADATION_POLICY = SyntheticDegradationPolicy()


def _apply_degradations(
    image: Image.Image,
    rng: random.Random,
    *,
    ink_bleed_intensity: float = 0.2,
    apply_grid: bool = False,
    apply_stamp: bool = False,
    apply_blur: bool = False,
    policy: SyntheticDegradationPolicy = _DEFAULT_DEGRADATION_POLICY,
) -> tuple[Image.Image, dict[str, int]]:
    """Apply deterministic scan degradations (uses Pillow fallback when Augraphy absent)."""
    intensity = clamp_ink_bleed_intensity(ink_bleed_intensity)
    out = image.convert("RGB")
    defects = {name: 0 for name in DEFECT_HEAD_NAMES}

    # InkBleed approximation: slight dilation via MinFilter weighted by intensity.
    if intensity >= 0.15:
        bleed = out.filter(ImageFilter.MinFilter(3))
        out = Image.blend(out, bleed, alpha=min(0.45, intensity))

    if apply_grid:
        draw = ImageDraw.Draw(out)
        w, h = out.size
        gy = rng.randint(4, max(5, h - 5))
        draw.line((0, gy, w, gy), fill=(80, 80, 80), width=1)
        defects["grid_intersection"] = 1

    if apply_stamp:
        overlay = Image.new("RGB", out.size, (255, 255, 255))
        draw = ImageDraw.Draw(overlay)
        cx = rng.randint(30, max(31, out.width - 30))
        cy = out.height // 2
        draw.ellipse((cx - 22, cy - 18, cx + 22, cy + 18), outline=(45, 95, 200), width=3)
        out = Image.blend(out, overlay, alpha=0.35)
        defects["stamp_occlusion"] = 1

    if apply_blur:
        out = out.filter(ImageFilter.GaussianBlur(radius=rng.uniform(0.5, 1.1)))
        defects["blur"] = 1
    elif rng.random() < policy.sharpen_prob:
        pct = policy.sharpen_percent_max if rng.random() < policy.high_contrast_edge_prob else 210
        out = out.filter(ImageFilter.UnsharpMask(radius=1.2, percent=pct, threshold=1))

    out = _apply_scan_noise(out, rng, policy)
    return out, defects


@dataclass(frozen=True)
class SyntheticSample:
    sample_id: str
    family_id: str
    cohort: str
    text: str
    image: Image.Image
    defects: dict[str, int]
    ink_bleed: float


class SyntheticCellGenerator:
    """Domain-neutral generator of RGB `48x192` table/numeric cell crops with defect labels."""

    def __init__(
        self,
        *,
        font_paths: Sequence[Path | str] | None = None,
        lexicon_provider: Callable[[], Sequence[str]] | None = None,
        seed: int = 20261224,
        policy: SyntheticDegradationPolicy = _DEFAULT_DEGRADATION_POLICY,
    ) -> None:
        self.rng = random.Random(seed)  # noqa: S311  # deterministic synthetic generator seed, non-crypto
        self.lexicon_provider = lexicon_provider
        self.policy = policy
        chosen_fonts: list[Path] = []
        for fp in font_paths or ():
            rep = verify_font_alphabet(fp)
            if not rep.passed:
                raise ValueError(rep.forbidden_reason or f"invalid_font:{fp}")
            chosen_fonts.append(Path(fp))
        if not chosen_fonts:
            chosen_fonts = discover_safe_fonts(limit=4)
        self.font_paths = tuple(chosen_fonts)

    def _sample_text(self) -> tuple[str, dict[str, int]]:
        hints = {name: 0 for name in DEFECT_HEAD_NAMES}
        kind = self.rng.choice(("decimal", "negative", "grouped", "symbol", "label", "wide_label", "ext"))
        if kind == "ext" and self.lexicon_provider is not None:
            pool = list(self.lexicon_provider())
            if pool:
                return self.rng.choice(pool), hints
        if kind == "decimal":
            sep = self.rng.choice((",", "."))
            hints["decimal_risk"] = 1
            if sep == ".":
                hints["comma_vs_dot"] = 1
            return f"{self.rng.randint(1, 999)}{sep}{self.rng.randint(0, 99):02d}", hints
        if kind == "negative":
            sign = self.rng.choice(("−", "-"))
            hints["missing_minus"] = 1
            return f"{sign}{self.rng.randint(1, 500)},{self.rng.randint(0, 99):02d}", hints
        if kind == "grouped":
            a = self.rng.randint(1, 99)
            b = self.rng.randint(0, 999)
            return f"{a} {b:03d},{self.rng.randint(0, 99):02d}", hints
        if kind == "symbol":
            sym = self.rng.choice(("×", "²", "³", "№", "∅", "%", "±", "°"))
            hints["unit_confusion"] = 1
            return f"{self.rng.randint(1, 99)}{sym}", hints
        if kind == "wide_label":
            w1, w2 = self.rng.choice(NEUTRAL_LABELS), self.rng.choice(NEUTRAL_LABELS)
            return (
                f"{w1} {self.rng.randint(1, 99)} — {w2} {self.rng.randint(1, 999)},{self.rng.randint(0, 99):02d}",
                hints,
            )
        return f"{self.rng.choice(NEUTRAL_LABELS)} {self.rng.randint(1, 99)}", hints

    def _load_font(self, size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
        if self.font_paths:
            fp = self.rng.choice(self.font_paths)
            return ImageFont.truetype(str(fp), size=size)
        return ImageFont.load_default()

    def _render_cell_canvas(self, text: str) -> Image.Image:
        pol = self.policy
        if self.rng.random() < pol.tight_crop_prob:
            cw = self.rng.randint(64, 280)
            ch = self.rng.randint(28, 110)
        else:
            cw, ch = CRITIC_IMAGE_WIDTH, CRITIC_IMAGE_HEIGHT
        canvas = _make_paper_canvas(cw, ch, self.rng, pol)
        draw = ImageDraw.Draw(canvas)
        _draw_cell_borders(draw, cw, ch, self.rng, pol)
        lines = [text]
        if self.rng.random() < pol.multiline_prob and ch >= 34:
            for _ in range(self.rng.choice((1, 2, 3))):
                extra_txt, _ = self._sample_text()
                lines.append(extra_txt)
        font_sz = max(14, min(32, int(ch * self.rng.uniform(0.32, 0.62) / max(1, len(lines) * 0.60))))
        font = self._load_font(font_sz)
        ink = self.rng.randint(pol.ink_luma_min, pol.ink_luma_max)
        stroke_w = 1 if self.rng.random() < pol.stroke_thick_prob else 0
        if self.rng.random() < pol.high_contrast_edge_prob:
            stroke_w = max(stroke_w, 2)
        align = self.rng.choice(("left", "center", "right"))
        line_h = int(font_sz * 1.12)
        y_start = max(1, (ch - line_h * len(lines)) // 2)
        for li, ln_txt in enumerate(lines):
            bb = draw.textbbox((0, 0), ln_txt, font=font, stroke_width=stroke_w)
            tw = max(0, bb[2] - bb[0])
            x = (
                max(2, (cw - tw) // 2)
                if align == "center"
                else (
                    max(2, cw - tw - self.rng.randint(2, 10))
                    if align == "right"
                    else self.rng.randint(2, max(3, min(14, cw // 8)))
                )
            )
            draw.text((x, y_start + li * line_h), ln_txt, fill=(ink, ink, ink), font=font, stroke_width=stroke_w)
        if canvas.size != (CRITIC_IMAGE_WIDTH, CRITIC_IMAGE_HEIGHT):
            canvas = canvas.resize((CRITIC_IMAGE_WIDTH, CRITIC_IMAGE_HEIGHT), Image.Resampling.BICUBIC)
        return canvas

    def generate(self, count: int, *, family_prefix: str = "syn_fam") -> list[SyntheticSample]:
        """Generate `count` deterministic synthetic RGB `48x192` crops."""
        if count <= 0:
            raise ValueError("count_must_be_positive")
        samples: list[SyntheticSample] = []
        for idx in range(count):
            text, text_defects = self._sample_text()
            canvas = self._render_cell_canvas(text)
            ink_bleed = round(self.rng.uniform(INK_BLEED_MIN, INK_BLEED_MAX), 4)
            degraded, img_defects = _apply_degradations(
                canvas,
                self.rng,
                ink_bleed_intensity=ink_bleed,
                apply_grid=self.rng.random() < 0.30,
                apply_stamp=self.rng.random() < 0.15,
                apply_blur=self.rng.random() < self.policy.heavy_blur_prob,
                policy=self.policy,
            )
            merged_defects = {name: int(bool(text_defects[name] or img_defects[name])) for name in DEFECT_HEAD_NAMES}
            samples.append(
                SyntheticSample(
                    sample_id=f"syn-{idx:06d}",
                    family_id=f"{family_prefix}_{idx // 10:04d}",
                    cohort="synthetic",
                    text=text,
                    image=degraded,
                    defects=merged_defects,
                    ink_bleed=ink_bleed,
                )
            )
        return samples
