"""Level-1 veto checks, reading-order DAG (ISDR/GSDR + XY-Cut++), diagnostics, and Level-2 arbiters."""

from __future__ import annotations

from collections import Counter, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re
from typing import Any

from adapters.ocr.layout.alignment import set_iou

_NUM_RE = re.compile(r"-?[0-9][0-9\s\u00a0]*(?:[.,][0-9]+)?")


def norm_text(text: str) -> str:
    return " ".join((text or "").split()).casefold().replace("ё", "е")


def norm_decimal(text: str) -> Decimal | None:
    m = _NUM_RE.fullmatch(" ".join((text or "").split()))
    if not m:
        return None
    raw = m.group(0).replace(" ", "").replace("\u00a0", "").replace(",", ".")
    try:
        return Decimal(raw)
    except InvalidOperation:
        return None


def parse_scale(raw: Any) -> Decimal:
    if raw is None or raw == "":
        return Decimal("1")
    try:
        return Decimal(str(raw))
    except InvalidOperation:
        return Decimal("1")


def effective_scale_factor(
    item: Mapping[str, Any],
    global_modifiers: Sequence[Mapping[str, Any]],
) -> Decimal:
    local = parse_scale(item.get("scale_factor"))
    if local != Decimal("1"):
        return local
    factor = Decimal("1")
    for mod in global_modifiers:
        if mod.get("kind") == "scale_multiplier" and mod.get("scope") in ("document", "page", "table"):
            factor *= parse_scale(mod.get("factor"))
    return factor


def check_global_modifiers(
    exp_mods: Sequence[Mapping[str, Any]],
    act_mods: Sequence[Mapping[str, Any]],
    *,
    scope_label: str,
) -> list[dict[str, Any]]:
    def _sig(m: Mapping[str, Any]) -> tuple[str, Decimal, str]:
        return (str(m.get("kind", "")), parse_scale(m.get("factor")).normalize(), str(m.get("scope", "")))

    exp_sigs = [_sig(m) for m in exp_mods]
    act_sigs = {_sig(m) for m in act_mods}
    issues: list[dict[str, Any]] = []
    for sig, raw in zip(exp_sigs, exp_mods, strict=True):
        if sig not in act_sigs:
            issues.append(
                {
                    "veto": "global_modifier_recall",
                    "scope_label": scope_label,
                    "kind": raw.get("kind"),
                    "expected_factor": format(sig[1], "f"),
                    "modifier_scope": raw.get("scope"),
                    "reason": "missing_or_altered_global_modifier",
                }
            )
    return issues


def check_state_tetrad(
    exp_item: Mapping[str, Any],
    act_item: Mapping[str, Any],
    *,
    location: dict[str, Any],
) -> dict[str, Any] | None:
    e_state = exp_item.get("value_state")
    a_state = act_item.get("value_state")
    if e_state is None and a_state is None:
        return None
    if e_state != a_state:
        return {
            "veto": "state_tetrad_exact_match",
            **location,
            "expected_state": e_state,
            "actual_state": a_state,
        }
    return None


def detect_silent_swaps(
    exp_table: Mapping[str, Any] | None,
    act_table: Mapping[str, Any] | None,
    *,
    page_no: int,
    block_id: str,
) -> list[dict[str, Any]]:
    """Detect permuted critical numeric values across rows/columns even with equal column sums."""
    if not exp_table or not act_table:
        return []
    exp_crit: dict[tuple[int, int], Decimal] = {}
    act_crit: dict[tuple[int, int], Decimal] = {}
    for c in exp_table.get("cells", []):
        if c.get("critical", False):
            d = norm_decimal(str(c.get("text", "")))
            if d is not None:
                exp_crit[(int(c["row"]), int(c["col"]))] = d
    for c in act_table.get("cells", []):
        if c.get("critical", False):
            d = norm_decimal(str(c.get("text", "")))
            if d is not None:
                act_crit[(int(c["row"]), int(c["col"]))] = d
    if not exp_crit or set(exp_crit) != set(act_crit):
        return []

    swaps: list[dict[str, Any]] = []
    cols = sorted({col for _, col in exp_crit})
    for col in cols:
        coords = sorted(coord for coord in exp_crit if coord[1] == col)
        e_vals = [exp_crit[c] for c in coords]
        a_vals = [act_crit[c] for c in coords]
        if e_vals != a_vals and Counter(e_vals) == Counter(a_vals):
            equal_sum = sum(e_vals, Decimal("0")) == sum(a_vals, Decimal("0"))
            swaps.append(
                {
                    "veto": "silent_swap_detector",
                    "page": page_no,
                    "block_id": block_id,
                    "col": col,
                    "equal_sum_masked": equal_sum,
                    "expected": [format(v, "f") for v in e_vals],
                    "actual": [format(v, "f") for v in a_vals],
                }
            )
    return swaps


def _dag_reachable(edges: Sequence[tuple[str, str]]) -> dict[str, set[str]]:
    adj: dict[str, set[str]] = {}
    nodes: set[str] = set()
    for u, v in edges:
        adj.setdefault(u, set()).add(v)
        nodes.add(u)
        nodes.add(v)
    reach: dict[str, set[str]] = {}
    for start in nodes:
        seen: set[str] = set()
        q = deque(adj.get(start, ()))
        while q:
            cur = q.popleft()
            if cur in seen:
                continue
            seen.add(cur)
            q.extend(adj.get(cur, ()))
        reach[start] = seen
    return reach


def _xy_cut_precedence_edges(blocks: Sequence[Mapping[str, Any]]) -> list[tuple[str, str]]:
    """Infer vertical reading-order edges only for horizontally overlapping blocks (XY-Cut++)."""
    edges: list[tuple[str, str]] = []
    for i, b1 in enumerate(blocks):
        x0_1, y0_1, x1_1, y1_1 = (float(v) for v in b1["bbox"])
        for j, b2 in enumerate(blocks):
            if i == j:
                continue
            x0_2, y0_2, x1_2, y1_2 = (float(v) for v in b2["bbox"])
            overlap_x = min(x1_1, x1_2) - max(x0_1, x0_2)
            min_w = min(x1_1 - x0_1, x1_2 - x0_2)
            if min_w > 0 and overlap_x >= 0.5 * min_w and y1_1 <= y0_2:
                edges.append((str(b1["block_id"]), str(b2["block_id"])))
    return edges


def evaluate_reading_order_dag(
    page_no: int,
    exp_page: Mapping[str, Any],
    act_blocks: Sequence[Mapping[str, Any]],
    matched_e_to_a: Mapping[str, int],
) -> tuple[list[dict[str, Any]], dict[str, float]]:
    """Evaluate strict DAG reading-order violations and compute ISDR/GSDR/page_set_IoU."""
    exp_blocks = list(exp_page.get("blocks", []))
    raw_edges = exp_page.get("strict_order_edges")
    strict_mode = raw_edges is not None
    if strict_mode:
        edges = [(str(e[0]), str(e[1])) for e in raw_edges]
    else:
        edges = _xy_cut_precedence_edges(exp_blocks)

    reach = _dag_reachable(edges)
    violations: list[dict[str, Any]] = []
    checked_edges = 0
    satisfied_edges = 0
    for u, v in edges:
        if u in matched_e_to_a and v in matched_e_to_a:
            checked_edges += 1
            if matched_e_to_a[u] < matched_e_to_a[v]:
                satisfied_edges += 1
            elif strict_mode:
                violations.append(
                    {
                        "page": page_no,
                        "from_block": u,
                        "to_block": v,
                        "reason": "strict_order_edge_inverted",
                    }
                )

    # Check global pairwise order preservation among strictly ordered pairs (GSDR/ISDR).
    e_boxes = [tuple(float(v) for v in b["bbox"]) for b in exp_blocks]
    a_boxes = [tuple(float(v) for v in b["bbox"]) for b in act_blocks]
    page_siou = set_iou(e_boxes, a_boxes) if (e_boxes and a_boxes) else (1.0 if not e_boxes and not a_boxes else 0.0)
    isdr = (satisfied_edges / checked_edges) if checked_edges > 0 else 1.0
    gsdr_total = 0
    gsdr_ok = 0
    for u, dests in reach.items():
        if u not in matched_e_to_a:
            continue
        for v in dests:
            if v in matched_e_to_a:
                gsdr_total += 1
                if matched_e_to_a[u] < matched_e_to_a[v]:
                    gsdr_ok += 1
    gsdr = (gsdr_ok / gsdr_total) if gsdr_total > 0 else 1.0
    return violations, {
        "isdr": round(isdr, 6),
        "gsdr": round(gsdr, 6),
        "page_set_iou": round(page_siou, 6),
        "dag_independent_reorders_allowed": page_siou >= 0.85 and not violations,
    }


@dataclass(frozen=True)
class CrossFamilyArbiter:
    """Enforces judge_family != candidate_family and temperature == 0.0."""

    judge_family: str
    candidate_family: str
    judge_fn: Callable[[Mapping[str, Any]], str]
    temperature: float = 0.0

    def __post_init__(self) -> None:
        if not self.judge_family or not self.candidate_family:
            raise ValueError("judge_family and candidate_family are required")
        if self.judge_family.strip().casefold() == self.candidate_family.strip().casefold():
            raise ValueError("cross_family_judge_violation")
        if self.temperature != 0.0:
            raise ValueError(f"judge_temperature_must_be_zero:{self.temperature}")

    def __call__(self, item: Mapping[str, Any]) -> str:
        return self.judge_fn(item)


@dataclass(frozen=True)
class PollArbiter:
    """Panel of LLM arbiters across distinct model families (majority vote, temp=0)."""

    arbiters: tuple[CrossFamilyArbiter, ...]

    def __post_init__(self) -> None:
        if len(self.arbiters) < 2:
            raise ValueError("poll_arbiter_requires_at_least_two_judges")
        families = {a.judge_family.strip().casefold() for a in self.arbiters}
        if len(families) < len(self.arbiters):
            raise ValueError("poll_arbiter_requires_distinct_judge_families")

    def __call__(self, item: Mapping[str, Any]) -> str:
        votes = [a(item) for a in self.arbiters]
        counts = Counter(votes)
        top_verdict, top_count = counts.most_common(1)[0]
        if top_count > len(votes) / 2.0:
            return top_verdict
        return "human_escalation"


def adjudicate_with_swap_ab(
    arbiter: Callable[[dict[str, Any]], str],
    item: dict[str, Any],
) -> tuple[str, bool]:
    """Run mandatory swap-A/B check; any flip triggers human_escalation."""
    item_ab = {**item, "pair_order": "AB"}
    item_ba = {
        **item,
        "pair_order": "BA",
        "expected_text": item.get("actual_text"),
        "actual_text": item.get("expected_text"),
        "expected_role": item.get("actual_role"),
        "actual_role": item.get("expected_role"),
    }
    v_ab = arbiter(item_ab)
    v_ba = arbiter(item_ba)
    if v_ab != v_ba:
        return "human_escalation", True
    return v_ab, False


def build_facade_semantic_arbiter(
    facade: Any,
    *,
    candidate_family: str,
    profile_id: str | None = None,
) -> CrossFamilyArbiter:
    """Build a D15 cross-family CrossFamilyArbiter backed by AgentFacade task 'semantic_arbiter'."""
    from adapters.providers.models import MediaArtifact, SelectionPolicy

    policy = SelectionPolicy(
        preferred_profile=profile_id,
        exclude_model_families=frozenset({candidate_family}),
    )
    probe_art = MediaArtifact(artifact_id="arbiter-probe", address={"scope": "semantic_arbiter"}, packing_mode="text_only")
    decision = facade.select("semantic_arbiter", probe_art, policy)
    judge_family = decision.profile.model_family if decision.ok and decision.profile is not None else "unavailable"

    def _judge(item: Mapping[str, Any]) -> str:
        art = MediaArtifact(
            artifact_id=str(item.get("block_id") or "arbiter-item"),
            address={"page": item.get("page"), "block_id": item.get("block_id")},
            packing_mode="text_only",
        )
        resp = facade.execute(
            "semantic_arbiter",
            art,
            variables={
                "expected_text": str(item.get("expected_text", "")),
                "actual_text": str(item.get("actual_text", "")),
                "pair_order": str(item.get("pair_order", "AB")),
                "role": str(item.get("expected_role", "")),
            },
            constraints=policy,
        )
        if not resp.ok or not isinstance(resp.data, dict):
            return "human_escalation"
        verdict = str(resp.data.get("verdict") or "")
        return verdict if verdict in ("layout_equivalent", "semantic_loss", "human_escalation") else "human_escalation"

    return CrossFamilyArbiter(judge_family=judge_family, candidate_family=candidate_family, judge_fn=_judge)
