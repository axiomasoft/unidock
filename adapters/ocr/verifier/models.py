"""Data models for `math-graph/1` and `math-audit/1` payloads."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from adapters.ocr.verifier.rational import (
    AUTHOR_DEFECT_PRIOR_DEFAULT,
    INT64_SAFE_LIMIT,
    OOV_NLL_DEFAULT,
    RatInterval,
    decimal_rounding_mode,
    default_address,
    ensure_address,
    exceeds_int64_safe_limit,
    format_decimal,
    format_fraction,
    half_ulp,
    one_ulp,
    parse_exact_decimal,
    parse_exact_fraction,
    policy_a_tolerance,
    policy_b_tolerance,
    preimage_interval,
    round_fraction,
)

FORMAL_STATUSES = frozenset({
    "verified_exact",
    "rounding_policy_gap",
    "ocr_error_confirmed",
    "source_arithmetic_defect",
    "structural_anomaly_suspected",
    "unresolved_conflict",
})

VALID_NODE_STATES = frozenset({"present", "zero", "empty", "absent", "gap"})
VALID_FACTOR_KINDS = frozenset({"prod_round", "dual_prod_round", "sum", "ratio_round", "linear_exact"})
VALID_ROUNDING_MODES = frozenset({"half_up", "half_even"})
VALID_SUM_POLICIES = frozenset({"A", "B"})


@dataclass(frozen=True)
class CandidateValue:
    value: str
    nll: str
    source: str = "ocr"

    def to_dict(self) -> dict[str, Any]:
        return {"value": self.value, "nll": self.nll, "source": self.source}


@dataclass(frozen=True)
class MathNode:
    node_id: str
    address: dict[str, Any]
    state: str
    observed_value: str | None = None
    raw_lexeme: str | None = None
    decimals: int = 2
    rounding_mode: str = "half_up"
    upper_bound: str | None = None
    allow_negative: bool = False
    row_index: int | None = None
    page: int | None = 1
    role: str = "value"
    candidates: tuple[CandidateValue, ...] = ()
    l3_probe_cost: str = "1"
    requires_audit: bool = False

    def initial_domain(self) -> RatInterval | None:
        if self.state == "empty":
            return None
        if self.state == "zero":
            return RatInterval.point(Fraction(0))
        if self.state == "present" and self.observed_value is not None:
            parsed = parse_exact_fraction(self.observed_value)
            if parsed is not None:
                return RatInterval.point(parsed)
        hi = parse_exact_fraction(self.upper_bound) if self.upper_bound is not None else None
        lo = (-hi if hi is not None else None) if self.allow_negative else Fraction(0)
        lo_inc = (hi is not None) if self.allow_negative else True
        return RatInterval(lo, hi, lo_inc, hi is not None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "address": ensure_address(
                self.address, fallback_part="math", fallback_ref=self.node_id, page=self.page or 1, row=self.row_index or 0
            ),
            "state": self.state,
            "observed_value": self.observed_value,
            "raw_lexeme": self.raw_lexeme,
            "decimals": int(self.decimals),
            "rounding_mode": self.rounding_mode,
            "upper_bound": self.upper_bound,
            "allow_negative": bool(self.allow_negative),
            "row_index": self.row_index,
            "page": self.page,
            "role": self.role,
            "candidates": [c.to_dict() for c in self.candidates],
            "l3_probe_cost": self.l3_probe_cost,
            "requires_audit": bool(self.requires_audit or self.state == "gap"),
        }


@dataclass(frozen=True)
class RatioEntry:
    catalog_id: str
    num: int
    den: int
    kind: str  # "exclusive" | "inclusive" | "scale" | "multiplier"

    def to_dict(self) -> dict[str, Any]:
        return {"catalog_id": self.catalog_id, "num": int(self.num), "den": int(self.den), "kind": self.kind}


@dataclass(frozen=True)
class MathFactor:
    factor_id: str
    kind: str
    inputs: tuple[str, ...]
    output: str
    signs: tuple[int, ...] = ()
    const_factors: tuple[str, ...] = ()
    ratio: tuple[int, int] | None = None
    addon_node: str | None = None
    decimals: int = 2
    rounding_mode: str = "half_up"
    sum_policy: str = "A"
    scale_unit: int | None = None
    author_defect_prior: str | None = None
    addresses: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "factor_id": self.factor_id,
            "kind": self.kind,
            "inputs": list(self.inputs),
            "output": self.output,
            "decimals": int(self.decimals),
            "rounding_mode": self.rounding_mode,
            "sum_policy": self.sum_policy,
            "addresses": [ensure_address(a, fallback_part="math", fallback_ref=self.factor_id) for a in self.addresses],
        }
        if self.signs:
            out["signs"] = [int(s) for s in self.signs]
        if self.const_factors:
            out["const_factors"] = list(self.const_factors)
        if self.ratio is not None:
            out["ratio"] = {"num": int(self.ratio[0]), "den": int(self.ratio[1])}
        if self.addon_node is not None:
            out["addon_node"] = self.addon_node
        if self.scale_unit is not None:
            out["scale_unit"] = int(self.scale_unit)
        if self.author_defect_prior is not None:
            out["author_defect_prior"] = self.author_defect_prior
        return out


@dataclass(frozen=True)
class SequenceGroup:
    group_id: str
    ordinals: tuple[int, ...]
    total_node: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"group_id": self.group_id, "ordinals": list(self.ordinals), "total_node": self.total_node}


@dataclass(frozen=True)
class PageSubtotal:
    page: int
    node_id: str
    value: str

    def to_dict(self) -> dict[str, Any]:
        return {"page": int(self.page), "node_id": self.node_id, "value": self.value}


@dataclass(frozen=True)
class ColumnRoleHypothesis:
    hypothesis_id: str
    label: str
    factors: tuple[MathFactor, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"hypothesis_id": self.hypothesis_id, "label": self.label, "factors": [f.to_dict() for f in self.factors]}


@dataclass(frozen=True)
class MathGraph:
    graph_id: str
    nodes: tuple[MathNode, ...]
    factors: tuple[MathFactor, ...]
    scale_unit: int = 1
    default_rounding_mode: str = "half_up"
    default_decimals: int = 2
    default_sum_policy: str = "A"
    author_defect_prior: str = "12.0"
    oov_nll_prior: str = "9.210"
    ratio_catalog: tuple[RatioEntry, ...] = ()
    sequence_groups: tuple[SequenceGroup, ...] = ()
    page_subtotals: tuple[PageSubtotal, ...] = ()
    column_role_hypotheses: tuple[ColumnRoleHypothesis, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "v": 1,
            "schema": "math-graph/1",
            "graph_id": self.graph_id,
            "scale_unit": int(self.scale_unit),
            "default_rounding": {
                "mode": self.default_rounding_mode,
                "decimals": int(self.default_decimals),
                "sum_policy": self.default_sum_policy,
            },
            "author_defect_prior": self.author_defect_prior,
            "oov_nll_prior": self.oov_nll_prior,
            "nodes": [n.to_dict() for n in self.nodes],
            "factors": [f.to_dict() for f in self.factors],
            "ratio_catalog": [r.to_dict() for r in self.ratio_catalog],
            "sequence_groups": [s.to_dict() for s in self.sequence_groups],
            "page_subtotals": [p.to_dict() for p in self.page_subtotals],
            "column_role_hypotheses": [h.to_dict() for h in self.column_role_hypotheses],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "MathGraph":
        dr = data.get("default_rounding") or {}
        nodes = tuple(
            MathNode(
                node_id=str(n["node_id"]),
                address=dict(n["address"]),
                state=str(n["state"]),
                observed_value=n.get("observed_value"),
                raw_lexeme=n.get("raw_lexeme"),
                decimals=int(n.get("decimals", 2)),
                rounding_mode=str(n.get("rounding_mode", "half_up")),
                upper_bound=n.get("upper_bound"),
                allow_negative=bool(n.get("allow_negative", False)),
                row_index=n.get("row_index"),
                page=n.get("page"),
                role=str(n.get("role", "value")),
                candidates=tuple(
                    CandidateValue(str(c["value"]), str(c["nll"]), str(c.get("source", "ocr")))
                    for c in (n.get("candidates") or ())
                ),
                l3_probe_cost=str(n.get("l3_probe_cost", "1")),
                requires_audit=bool(n.get("requires_audit", False)),
            )
            for n in (data.get("nodes") or ())
        )

        def _pf(f: Mapping[str, Any]) -> MathFactor:
            r = f.get("ratio")
            return MathFactor(
                factor_id=str(f["factor_id"]),
                kind=str(f["kind"]),
                inputs=tuple(str(x) for x in (f.get("inputs") or ())),
                output=str(f["output"]),
                signs=tuple(int(s) for s in (f.get("signs") or ())),
                const_factors=tuple(str(c) for c in (f.get("const_factors") or ())),
                ratio=(int(r["num"]), int(r["den"])) if isinstance(r, Mapping) else None,
                addon_node=f.get("addon_node"),
                decimals=int(f.get("decimals", 2)),
                rounding_mode=str(f.get("rounding_mode", "half_up")),
                sum_policy=str(f.get("sum_policy", "A")),
                scale_unit=int(f["scale_unit"]) if f.get("scale_unit") is not None else None,
                author_defect_prior=f.get("author_defect_prior"),
                addresses=tuple(dict(a) for a in (f.get("addresses") or ())),
            )

        return cls(
            graph_id=str(data["graph_id"]),
            scale_unit=int(data.get("scale_unit", 1)),
            default_rounding_mode=str(dr.get("mode", "half_up")),
            default_decimals=int(dr.get("decimals", 2)),
            default_sum_policy=str(dr.get("sum_policy", "A")),
            author_defect_prior=str(data.get("author_defect_prior", "12.0")),
            oov_nll_prior=str(data.get("oov_nll_prior", "9.210")),
            nodes=nodes,
            factors=tuple(_pf(f) for f in (data.get("factors") or ())),
            ratio_catalog=tuple(
                RatioEntry(str(r["catalog_id"]), int(r["num"]), int(r["den"]), str(r["kind"]))
                for r in (data.get("ratio_catalog") or ())
            ),
            sequence_groups=tuple(
                SequenceGroup(str(s["group_id"]), tuple(int(x) for x in s["ordinals"]), s.get("total_node"))
                for s in (data.get("sequence_groups") or ())
            ),
            page_subtotals=tuple(
                PageSubtotal(int(p["page"]), str(p["node_id"]), str(p["value"]))
                for p in (data.get("page_subtotals") or ())
            ),
            column_role_hypotheses=tuple(
                ColumnRoleHypothesis(str(h["hypothesis_id"]), str(h["label"]), tuple(_pf(f) for f in (h.get("factors") or ())))
                for h in (data.get("column_role_hypotheses") or ())
            ),
        )


@dataclass(frozen=True)
class PrefilterAnomaly:
    code: str
    kind: str
    factor_ids: tuple[str, ...]
    node_ids: tuple[str, ...]
    addresses: tuple[dict[str, Any], ...]
    delta: str | None
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code, "kind": self.kind, "factor_ids": list(self.factor_ids),
            "node_ids": list(self.node_ids), "addresses": [dict(a) for a in self.addresses],
            "delta": self.delta, "detail": self.detail,
        }


@dataclass(frozen=True)
class ComponentResult:
    component_id: str
    status: str
    node_ids: tuple[str, ...]
    factor_ids: tuple[str, ...]
    mus_factors: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "component_id": self.component_id, "status": self.status,
            "node_ids": list(self.node_ids), "factor_ids": list(self.factor_ids),
            "mus_factors": list(self.mus_factors),
        }


@dataclass(frozen=True)
class Assumption:
    kind: str
    target_id: str
    cost: str
    suggested_value: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "target_id": self.target_id, "cost": self.cost, "suggested_value": self.suggested_value}


@dataclass(frozen=True)
class Diagnosis:
    rank: int
    assumptions: tuple[Assumption, ...]
    total_cost: str
    posterior_weight: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": int(self.rank), "assumptions": [a.to_dict() for a in self.assumptions],
            "total_cost": self.total_cost, "posterior_weight": self.posterior_weight,
        }


@dataclass(frozen=True)
class NodeFinding:
    node_id: str
    address: dict[str, Any]
    status: str
    observed_value: str | None
    expected_value: str | None
    delta: str | None
    applied_to_observed: bool = False
    requires_visual_proof: bool = False
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id, "address": dict(self.address), "status": self.status,
            "observed_value": self.observed_value, "expected_value": self.expected_value,
            "delta": self.delta, "applied_to_observed": False,
            "requires_visual_proof": bool(self.requires_visual_proof), "detail": self.detail,
        }


@dataclass(frozen=True)
class ProbeCandidate:
    node_id: str
    address: dict[str, Any]
    voi_score: str
    entropy_reduction: str
    probe_cost: str
    priority: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id, "address": dict(self.address), "voi_score": self.voi_score,
            "entropy_reduction": self.entropy_reduction, "probe_cost": self.probe_cost,
            "priority": int(self.priority),
        }


@dataclass(frozen=True)
class OverlayRecord:
    overlay_id: str
    node_id: str
    address: dict[str, Any]
    layer: str
    observed_value: str | None
    verified_value: str | None
    status: str
    applied_to_observed: bool = False
    requires_visual_proof: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "overlay_id": self.overlay_id, "node_id": self.node_id, "address": dict(self.address),
            "layer": self.layer, "observed_value": self.observed_value,
            "verified_value": self.verified_value, "status": self.status,
            "applied_to_observed": False, "requires_visual_proof": bool(self.requires_visual_proof),
        }


@dataclass(frozen=True)
class MathAuditReport:
    graph_id: str
    solver_backend: str
    overall_status: str
    prefilter_anomalies: tuple[PrefilterAnomaly, ...]
    components: tuple[ComponentResult, ...]
    node_findings: tuple[NodeFinding, ...]
    diagnoses: tuple[Diagnosis, ...]
    l3_probe_queue: tuple[ProbeCandidate, ...]
    overlays: tuple[OverlayRecord, ...] = ()
    num_workers: int = 1
    random_seed: int = 42
    int64_safe_limit: int = INT64_SAFE_LIMIT
    confidence_boost_applied: bool = False
    observed_mutated: bool = False
    peak_rss_kib: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "v": 1, "schema": "math-audit/1", "graph_id": self.graph_id,
            "solver_backend": self.solver_backend,
            "deterministic_config": {
                "num_workers": 1, "random_seed": int(self.random_seed),
                "int64_safe_limit": int(self.int64_safe_limit),
            },
            "overall_status": self.overall_status,
            "confidence_boost_applied": False, "observed_mutated": False,
            "prefilter_anomalies": [a.to_dict() for a in self.prefilter_anomalies],
            "components": [c.to_dict() for c in self.components],
            "node_findings": [f.to_dict() for f in self.node_findings],
            "diagnoses": [d.to_dict() for d in self.diagnoses],
            "l3_probe_queue": [p.to_dict() for p in self.l3_probe_queue],
            "overlays": [o.to_dict() for o in self.overlays],
        }
