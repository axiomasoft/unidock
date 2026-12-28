"""Black-box VLM Geometric Risk Control (GRC) and pre-reserved EVPV/K=3 batch plans."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageOps

from adapters.ocr.cascade.evidence import EvidenceBundle, _encode_png

VERBALIZED_CONF_KEYS = frozenset({"confidence", "verbalized_confidence", "self_confidence", "prob", "logprob"})
ALLOWED_GRC_K = frozenset({3, 4, 5})


def strip_verbalized_confidence(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Remove any raw verbalized VLM confidence field so callers cannot rely on it."""
    out: dict[str, Any] = {}
    for k, v in payload.items():
        if str(k).lower() in VERBALIZED_CONF_KEYS:
            continue
        if isinstance(v, Mapping):
            out[k] = strip_verbalized_confidence(v)
        elif isinstance(v, list):
            out[k] = [strip_verbalized_confidence(x) if isinstance(x, Mapping) else x for x in v]
        else:
            out[k] = v
    return out


def _levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            curr[j] = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + (0 if ca == cb else 1))
        prev = curr
    return prev[-1]


def build_grc_views(image: Image.Image, *, k: int = 3) -> tuple[tuple[str, Image.Image], ...]:
    """Generate `K in {3, 4, 5}` deterministic geometric crop views for GRC."""
    if k not in ALLOWED_GRC_K:
        raise ValueError(f"grc_k_must_be_3_to_5:{k}")
    rgb = image.convert("RGB")
    w, h = rgb.size
    pad_img = ImageOps.expand(rgb, border=max(4, min(16, min(w, h) // 10)), fill="#FFFFFF")
    rot_pos = rgb.rotate(1.5, resample=Image.Resampling.BILINEAR, expand=False, fillcolor="#FFFFFF")
    views: list[tuple[str, Image.Image]] = [
        ("identity", rgb.copy()),
        ("expanded_pad", pad_img),
        ("rotate_pos_1p5", rot_pos),
    ]
    if k >= 4:
        rot_neg = rgb.rotate(-1.5, resample=Image.Resampling.BILINEAR, expand=False, fillcolor="#FFFFFF")
        views.append(("rotate_neg_1p5", rot_neg))
    if k >= 5:
        sw, sh = max(1, int(round(w * 0.95))), max(1, int(round(h * 0.95)))
        scaled = rgb.resize((sw, sh), Image.Resampling.BILINEAR)
        canvas = Image.new("RGB", (w, h), "#FFFFFF")
        canvas.paste(scaled, ((w - sw) // 2, (h - sh) // 2))
        views.append(("scale_0p95", canvas))
    return tuple(views)


def build_grc_bundles(bundle: EvidenceBundle, *, k: int = 3) -> tuple[EvidenceBundle, ...]:
    """Create `K` Blind-First EvidenceBundle views from a base bundle (zero OCR hints)."""
    import io

    with Image.open(io.BytesIO(bundle.png_bytes)) as im:
        views = build_grc_views(im, k=k)
    out: list[EvidenceBundle] = []
    for _name, view_img in views:
        png, _sha = _encode_png(view_img, bundle.dpi)
        out.append(
            EvidenceBundle.create(
                address=bundle.address,
                png_bytes=png,
                image_size=view_img.size,
                dpi=bundle.dpi,
                pdf_mpt=bundle.pdf_mpt,
                header=bundle.header,
                footnotes=bundle.footnotes,
                candidates=bundle.candidates,
                conflict_card=bundle.conflict_card,
                packing_mode=bundle.packing_mode,
                border_ink_contact=bundle.border_ink_contact,
            )
        )
    return tuple(out)


@dataclass(frozen=True)
class GrcResult:
    mode_reading: str
    mode_support_q: float
    edit_dispersion_delta: float
    grc_score: float
    view_count: int
    accepted: bool
    verbalized_confidence_used: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode_reading": self.mode_reading,
            "mode_support_q": round(self.mode_support_q, 6),
            "edit_dispersion_delta": round(self.edit_dispersion_delta, 6),
            "grc_score": round(self.grc_score, 6),
            "view_count": self.view_count,
            "accepted": self.accepted,
            "verbalized_confidence_used": False,
        }


def evaluate_grc_readings(
    readings: Sequence[str | Mapping[str, Any]],
    *,
    criticality: str = "critical_numeric",
    min_support: float | None = None,
) -> GrcResult:
    """Aggregate K geometric view readings using mode support `q(I)` and edit dispersion `Δ(I)`."""
    texts: list[str] = []
    for item in readings:
        if isinstance(item, Mapping):
            cleaned = strip_verbalized_confidence(item)
            texts.append(str(cleaned.get("raw_lexeme") or cleaned.get("text") or "").strip())
        else:
            texts.append(str(item).strip())
    k = len(texts)
    if k == 0:
        return GrcResult("", 0.0, 1.0, 0.0, 0, False, False)
    counts = Counter(texts)
    # Deterministic tie-break: highest count, then lexicographically smallest text.
    mode_text, mode_count = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0]
    q_support = mode_count / float(k)
    max_len = max((len(t) for t in texts), default=1) or 1
    dispersion = sum(_levenshtein(t, mode_text) / float(max_len) for t in texts) / float(k)
    grc_score = max(0.0, min(1.0, q_support * (1.0 - dispersion)))
    req = (1.0 if criticality == "critical_numeric" else (2.0 / 3.0)) if min_support is None else float(min_support)
    accepted = (
        bool(mode_text) and q_support >= req and dispersion == 0.0
        if req >= 1.0
        else (bool(mode_text) and grc_score > req)
    )
    return GrcResult(
        mode_reading=mode_text,
        mode_support_q=q_support,
        edit_dispersion_delta=dispersion,
        grc_score=grc_score,
        view_count=k,
        accepted=accepted,
        verbalized_confidence_used=False,
    )


@dataclass(frozen=True)
class GrcPackagePlan:
    target_id: str
    mode: str  # "evpv_single" | "grc_k3_prereserved"
    view_count: int
    reserved_usd8: int
    max_retries: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_id": self.target_id,
            "mode": self.mode,
            "view_count": self.view_count,
            "reserved_usd8": self.reserved_usd8,
            "max_retries": 0,
        }


def plan_agent_grc_package(
    target_id: str,
    *,
    arithmetic_mismatch: bool,
    criticality: str,
    unit_cost_usd8: int,
) -> GrcPackagePlan:
    """EVPV (K=1) on ordinary tail; pre-reserved K=3 batch only on critical arithmetic mismatch."""
    if unit_cost_usd8 < 0:
        raise ValueError("negative_unit_cost")
    if arithmetic_mismatch and criticality == "critical_numeric":
        return GrcPackagePlan(
            target_id=target_id,
            mode="grc_k3_prereserved",
            view_count=3,
            reserved_usd8=3 * unit_cost_usd8,
            max_retries=0,
        )
    return GrcPackagePlan(
        target_id=target_id,
        mode="evpv_single",
        view_count=1,
        reserved_usd8=unit_cost_usd8,
        max_retries=0,
    )
