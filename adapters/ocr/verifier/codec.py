"""Serialization and deserialization codec for `math-graph/1` and `math-audit/1` payloads."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def parse_math_factor(f: Mapping[str, Any]):
    from adapters.ocr.verifier.models import MathFactor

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


def math_graph_from_dict(data: Mapping[str, Any]):
    from adapters.ocr.verifier.models import (
        CandidateValue,
        ColumnRoleHypothesis,
        MathGraph,
        MathNode,
        PageSubtotal,
        RatioEntry,
        SequenceGroup,
    )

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
    return MathGraph(
        graph_id=str(data["graph_id"]),
        scale_unit=int(data.get("scale_unit", 1)),
        default_rounding_mode=str(dr.get("mode", "half_up")),
        default_decimals=int(dr.get("decimals", 2)),
        default_sum_policy=str(dr.get("sum_policy", "A")),
        author_defect_prior=str(data.get("author_defect_prior", "12.0")),
        oov_nll_prior=str(data.get("oov_nll_prior", "9.210")),
        nodes=nodes,
        factors=tuple(parse_math_factor(f) for f in (data.get("factors") or ())),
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
            ColumnRoleHypothesis(
                str(h["hypothesis_id"]),
                str(h["label"]),
                tuple(parse_math_factor(f) for f in (h.get("factors") or ())),
            )
            for h in (data.get("column_role_hypotheses") or ())
        ),
    )


def math_graph_to_dict(graph: Any) -> dict[str, Any]:
    return {
        "v": 1,
        "schema": "math-graph/1",
        "graph_id": graph.graph_id,
        "scale_unit": int(graph.scale_unit),
        "default_rounding": {
            "mode": graph.default_rounding_mode,
            "decimals": int(graph.default_decimals),
            "sum_policy": graph.default_sum_policy,
        },
        "author_defect_prior": graph.author_defect_prior,
        "oov_nll_prior": graph.oov_nll_prior,
        "nodes": [n.to_dict() for n in graph.nodes],
        "factors": [f.to_dict() for f in graph.factors],
        "ratio_catalog": [r.to_dict() for r in graph.ratio_catalog],
        "sequence_groups": [s.to_dict() for s in graph.sequence_groups],
        "page_subtotals": [p.to_dict() for p in graph.page_subtotals],
        "column_role_hypotheses": [h.to_dict() for h in graph.column_role_hypotheses],
    }


def math_audit_to_dict(report: Any) -> dict[str, Any]:
    return {
        "v": 1,
        "schema": "math-audit/1",
        "graph_id": report.graph_id,
        "solver_backend": report.solver_backend,
        "deterministic_config": {
            "num_workers": 1,
            "random_seed": int(report.random_seed),
            "int64_safe_limit": int(report.int64_safe_limit),
        },
        "overall_status": report.overall_status,
        "confidence_boost_applied": False,
        "observed_mutated": False,
        "prefilter_anomalies": [a.to_dict() for a in report.prefilter_anomalies],
        "components": [c.to_dict() for c in report.components],
        "node_findings": [f.to_dict() for f in report.node_findings],
        "diagnoses": [d.to_dict() for d in report.diagnoses],
        "l3_probe_queue": [p.to_dict() for p in report.l3_probe_queue],
        "overlays": [o.to_dict() for o in report.overlays],
    }


__all__ = [
    "math_audit_to_dict",
    "math_graph_from_dict",
    "math_graph_to_dict",
    "parse_math_factor",
]
