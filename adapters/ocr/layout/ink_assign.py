"""Ink-aware token assignment, unary sign gluing (`-`, `−`, `+`), and strict 4-state cell values."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re
from typing import Any

from PIL import Image

from adapters.ocr.cascade.evidence import EvidenceBundle, crop_evidence_png

UNARY_SIGNS = frozenset({"-", "−", "+"})
DEFAULT_WALL_THRESHOLD = 0.5
DEFAULT_MAX_COST = 2.4
DEFAULT_MIN_MARGIN = 0.45
_NUMERIC_BODY_RE = re.compile(r"^[0-9]{1,3}(?:[\s\u00a0\u202f][0-9]{3})*(?:[.,][0-9]+)?$|^[0-9]+(?:[.,][0-9]+)?$")
_ABSENT_MARKERS = frozenset({"—", "–", "-", "n/a", "N/A"})


@dataclass(frozen=True)
class Token:
    token_id: int | str
    box: tuple[float, float, float, float]
    text: str
    confidence: float = 1.0
    source_ids: tuple[int | str, ...] = ()

    def all_ids(self) -> tuple[int | str, ...]:
        return self.source_ids if self.source_ids else (self.token_id,)


@dataclass(frozen=True)
class UnassignedGap:
    token_id: int | str
    source_ids: tuple[int | str, ...]
    text: str
    box_px: tuple[float, float, float, float]
    best_cost: float | None
    runner_up_cost: float | None
    reason: str
    evidence_bundle_id: str | None


@dataclass(frozen=True)
class AssignmentResult:
    cell_tokens: dict[int, list[Token]]
    cell_states: dict[int, tuple[str, str, str | None]]  # (state, text, decimal_str|None)
    unassigned_gaps: tuple[UnassignedGap, ...]
    evidence_bundles: tuple[EvidenceBundle, ...]


def parse_strict_decimal(text: str) -> str | None:
    """Return canonical exact Decimal string or None without guessing ambiguous dots/units."""
    norm = " ".join(text.strip().replace("\u00a0", " ").replace("\u202f", " ").split())
    if not norm or "\n" in norm or len(norm) > 80:
        return None
    sign = ""
    if norm[0] in UNARY_SIGNS:
        sign = "-" if norm[0] in ("-", "−") else "+"
        norm = norm[1:].strip()
    if not _NUMERIC_BODY_RE.fullmatch(norm):
        return None
    raw = (sign if sign == "-" else "") + norm.replace(" ", "").replace(",", ".")
    try:
        return format(Decimal(raw), "f")
    except InvalidOperation:
        return None


def glue_unary_signs(
    tokens: Sequence[Token],
    *,
    v_wall_strength_fn: Callable[[float, float, float, float], float] | None = None,
    wall_threshold: float = DEFAULT_WALL_THRESHOLD,
) -> list[Token]:
    """Glue standalone unary sign `{"-", "−", "+"}` with right-hand number when no strong wall separates them."""
    ordered = sorted(tokens, key=lambda t: (0.5 * (t.box[1] + t.box[3]), t.box[0]))
    paired_sign: dict[int, int] = {}
    consumed_nums: set[int] = set()
    # Pass 1: match signs to right-hand numbers before emitting so j < i never duplicates.
    for i, tok in enumerate(ordered):
        if i in consumed_nums:
            continue
        stripped = tok.text.strip()
        if stripped not in UNARY_SIGNS:
            continue
        sx0, sy0, sx1, sy1 = tok.box
        sh = max(1.0, sy1 - sy0)
        best_j = None
        best_dx = 1e18
        for j, cand in enumerate(ordered):
            if j == i or j in consumed_nums or j in paired_sign:
                continue
            ctext = cand.text.strip()
            if not _NUMERIC_BODY_RE.fullmatch(ctext.replace("\u00a0", " ").replace("\u202f", " ")):
                continue
            cx0, cy0, cx1, cy1 = cand.box
            ch = max(1.0, cy1 - cy0)
            v_ov = min(sy1, cy1) - max(sy0, cy0)
            if v_ov < 0.5 * min(sh, ch):
                continue
            dx = cx0 - sx1
            if -2.0 <= dx <= 1.5 * ch and dx < best_dx:
                wall = v_wall_strength_fn(sx1, min(sy0, cy0), cx0, max(sy1, cy1)) if v_wall_strength_fn else 0.0
                if wall < wall_threshold:
                    best_dx = dx
                    best_j = j
        if best_j is not None:
            paired_sign[i] = best_j
            consumed_nums.add(best_j)
    # Pass 2: emit glued signs and unconsumed tokens exactly once.
    out: list[Token] = []
    for i, tok in enumerate(ordered):
        if i in consumed_nums:
            continue
        if i in paired_sign:
            cand = ordered[paired_sign[i]]
            sx0, sy0, sx1, sy1 = tok.box
            cx0, cy0, cx1, cy1 = cand.box
            stripped = tok.text.strip()
            sign_char = "−" if stripped == "−" else stripped
            out.append(
                Token(
                    token_id=cand.token_id,
                    box=(min(sx0, cx0), min(sy0, cy0), max(sx1, cx1), max(sy1, cy1)),
                    text=f"{sign_char}{cand.text.strip()}",
                    confidence=min(tok.confidence, cand.confidence),
                    source_ids=tok.all_ids() + cand.all_ids(),
                )
            )
        else:
            out.append(tok)
    return out


def _ioa(tok_box: tuple[float, float, float, float], cell_box: tuple[float, float, float, float]) -> float:
    x0, y0, x1, y1 = tok_box
    cx0, cy0, cx1, cy1 = cell_box
    area = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    if area <= 0.0:
        return 0.0
    ix = max(0.0, min(x1, cx1) - max(x0, cx0))
    iy = max(0.0, min(y1, cy1) - max(y0, cy0))
    return (ix * iy) / area


def _barrier_cost(
    tok_box: tuple[float, float, float, float],
    cell_box: tuple[float, float, float, float],
    h_wall_strength: Sequence[Sequence[float]] | None,
    v_wall_strength: Sequence[Sequence[float]] | None,
    x_axes: Sequence[float],
    y_axes: Sequence[float],
) -> float:
    if not x_axes or not y_axes:
        return 0.0
    tx0, ty0, tx1, ty1 = tok_box
    tcx, tcy = 0.5 * (tx0 + tx1), 0.5 * (ty0 + ty1)
    cx0, cy0, cx1, cy1 = cell_box
    ccx, ccy = 0.5 * (cx0 + cx1), 0.5 * (cy0 + cy1)
    barrier = 0.0
    lo_x, hi_x = min(tcx, ccx), max(tcx, ccx)
    lo_y, hi_y = min(tcy, ccy), max(tcy, ccy)
    # Count strong walls crossed between token centroid and cell interior.
    if v_wall_strength:
        r_idx = max(0, min(len(v_wall_strength) - 1, sum(1 for y in y_axes[1:-1] if tcy > y)))
        for ci, x_ax in enumerate(x_axes):
            if lo_x < x_ax < hi_x and ci < len(v_wall_strength[r_idx]):
                barrier += 3.0 * float(v_wall_strength[r_idx][ci])
    if h_wall_strength:
        c_idx = max(0, min(len(h_wall_strength[0]) - 1, sum(1 for x in x_axes[1:-1] if tcx > x)))
        for ri, y_ax in enumerate(y_axes):
            if lo_y < y_ax < hi_y and ri < len(h_wall_strength) and c_idx < len(h_wall_strength[ri]):
                barrier += 3.0 * float(h_wall_strength[ri][c_idx])
    return barrier


def _cell_order_text(tokens: Sequence[Token]) -> str:
    if not tokens:
        return ""
    lines: list[list[Token]] = []
    for tok in sorted(tokens, key=lambda t: (t.box[1] + t.box[3], t.box[0])):
        if lines:
            ref = lines[-1][0].box
            ov = min(ref[3], tok.box[3]) - max(ref[1], tok.box[1])
            if ov >= 0.5 * min(ref[3] - ref[1], tok.box[3] - tok.box[1]):
                lines[-1].append(tok)
                continue
        lines.append([tok])
    for ln in lines:
        ln.sort(key=lambda t: t.box[0])
    return "\n".join(" ".join(t.text for t in ln) for ln in lines)


def _make_evidence_bundle(
    page_image: Image.Image | None,
    box: tuple[float, float, float, float],
    *,
    dpi: int,
    address_base: dict[str, Any] | None,
    text: str,
    reason: str,
) -> EvidenceBundle | None:
    if page_image is None:
        return None
    eff_dpi = max(300, min(400, int(dpi)))
    x0, y0, x1, y1 = (int(round(v)) for v in box)
    x0 = max(0, min(page_image.width - 1, x0))
    y0 = max(0, min(page_image.height - 1, y0))
    x1 = max(x0 + 1, min(page_image.width, x1))
    y1 = max(y0 + 1, min(page_image.height, y1))
    png, size, _sha = crop_evidence_png(page_image, (x0, y0, x1, y1), dpi=eff_dpi)
    return EvidenceBundle.create(
        address=dict(address_base or {"page": 1, "layer": "tsr"}),
        png_bytes=png,
        image_size=size,
        dpi=eff_dpi,
        candidates=(text,) if text else (),
        conflict_card={"kind": reason, "text": text},
    )


def assign_tokens_ink_aware(
    cells: Sequence[dict[str, Any]],
    tokens: Sequence[Token],
    *,
    h_wall_strength: Sequence[Sequence[float]] | None = None,
    v_wall_strength: Sequence[Sequence[float]] | None = None,
    x_axes: Sequence[float] = (),
    y_axes: Sequence[float] = (),
    page_image: Image.Image | None = None,
    dpi: int = 300,
    address_base: dict[str, Any] | None = None,
    max_cost: float = DEFAULT_MAX_COST,
    min_margin: float = DEFAULT_MIN_MARGIN,
    wall_threshold: float = DEFAULT_WALL_THRESHOLD,
) -> AssignmentResult:
    """Assign tokens using `J(t,c) = 2.2*(1-IoA) + C_barrier + 2.0*d_y/h_t + C_align` with zero silent drops."""
    def _v_wall_between(x0: float, y0: float, x1: float, y1: float) -> float:
        if not v_wall_strength or not x_axes or not y_axes:
            return 0.0
        ym = 0.5 * (y0 + y1)
        r_idx = max(0, min(len(v_wall_strength) - 1, sum(1 for y in y_axes[1:-1] if ym > y)))
        strength = 0.0
        for ci, x_ax in enumerate(x_axes):
            if x0 <= x_ax <= x1 and ci < len(v_wall_strength[r_idx]):
                strength = max(strength, float(v_wall_strength[r_idx][ci]))
        return strength

    glued = glue_unary_signs(tokens, v_wall_strength_fn=_v_wall_between, wall_threshold=wall_threshold)
    cell_tokens: dict[int, list[Token]] = {i: [] for i in range(len(cells))}
    gaps: list[UnassignedGap] = []
    bundles: list[EvidenceBundle] = []

    for tok in glued:
        tx0, ty0, tx1, ty1 = tok.box
        ht = max(1.0, ty1 - ty0)
        tcy = 0.5 * (ty0 + ty1)
        scores: list[tuple[float, int]] = []
        for idx, cell in enumerate(cells):
            cbox = tuple(float(v) for v in cell["box_px"])
            cx0, cy0, cx1, cy1 = cbox
            ioa = _ioa(tok.box, cbox)
            # Only consider overlapping cells or close vertical/horizontal neighbors to stay fast on 20x50 tables.
            if ioa == 0.0 and (tx1 < cx0 - 2.0 * ht or tx0 > cx1 + 2.0 * ht or ty1 < cy0 - 2.0 * ht or ty0 > cy1 + 2.0 * ht):
                continue
            dy = 0.0 if cy0 <= tcy <= cy1 else min(abs(tcy - cy0), abs(tcy - cy1))
            cbar = _barrier_cost(tok.box, cbox, h_wall_strength, v_wall_strength, x_axes, y_axes)
            calign = 0.0 if (cx0 <= 0.5 * (tx0 + tx1) <= cx1) else 0.35
            cost = 2.2 * (1.0 - ioa) + cbar + 2.0 * (dy / ht) + calign
            scores.append((cost, idx))
        scores.sort(key=lambda p: (p[0], p[1]))
        if not scores:
            bundle = _make_evidence_bundle(page_image, tok.box, dpi=dpi, address_base=address_base, text=tok.text, reason="no_candidate_cell")
            if bundle is not None:
                bundles.append(bundle)
            gaps.append(UnassignedGap(tok.token_id, tok.all_ids(), tok.text, tok.box, None, None, "unassigned_gap", bundle.bundle_id if bundle else None))
            continue

        best_cost, best_idx = scores[0]
        runner_cost = scores[1][0] if len(scores) > 1 else None
        margin_fail = runner_cost is not None and (runner_cost - best_cost) < min_margin
        if best_cost > max_cost or margin_fail:
            reason = "unassigned_gap_high_cost" if best_cost > max_cost else "unassigned_gap_low_margin"
            bundle = _make_evidence_bundle(page_image, tok.box, dpi=dpi, address_base=address_base, text=tok.text, reason=reason)
            if bundle is not None:
                bundles.append(bundle)
            gaps.append(UnassignedGap(tok.token_id, tok.all_ids(), tok.text, tok.box, round(best_cost, 4), round(runner_cost, 4) if runner_cost is not None else None, reason, bundle.bundle_id if bundle else None))
        else:
            cell_tokens[best_idx].append(tok)

    cell_states: dict[int, tuple[str, str, str | None]] = {}
    for idx, cell in enumerate(cells):
        toks = cell_tokens[idx]
        text = _cell_order_text(toks)
        if not toks:
            cell_states[idx] = ("absent" if cell.get("explicit_absent") else "empty", "", None)
        else:
            dec = parse_strict_decimal(text)
            if dec is not None:
                # Strict 4-state: numeric 0 / -0 / 0,00 is ALWAYS "value", never "empty" or "absent".
                cell_states[idx] = ("value", text, dec)
            elif text.strip() in _ABSENT_MARKERS:
                cell_states[idx] = ("absent", text, None)
            else:
                cell_states[idx] = ("value", text, None)

    return AssignmentResult(cell_tokens, cell_states, tuple(gaps), tuple(bundles))
