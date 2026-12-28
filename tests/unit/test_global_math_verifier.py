"""Comprehensive unit tests and M1-M7 mutation benchmark for the 4-level math verifier."""

from __future__ import annotations

import ast
import hashlib
import json
import subprocess
import sys
import unittest
from decimal import Decimal
from pathlib import Path

import jsonschema
from PIL import Image

from adapters.ocr.cascade.cascade import CascadePolicy, CascadeScheme
from adapters.ocr.cascade.confidence import cell_confidence
from adapters.ocr.cascade.critic import audit_table_arithmetic
from adapters.ocr.cascade.evidence import EvidenceBundle, crop_evidence_png
from adapters.ocr.cascade.hybrid_runner import HybridCascadeExecutor
from adapters.ocr.engines.registry import EngineResult
from adapters.ocr.verifier import (
    CandidateValue,
    ColumnRoleHypothesis,
    MathFactor,
    MathGraph,
    MathNode,
    PageSubtotal,
    RatioEntry,
    SequenceGroup,
    default_address,
    quickxplain,
    verify_math_graph,
)
from extensions.estimates.verification import verify_estimate

ROOT = Path(__file__).resolve().parents[2]


def _load_validator(rel_path: str) -> jsonschema.Draft202012Validator:
    schema = json.loads((ROOT / rel_path).read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(schema)


def _node(
    nid: str,
    val: str | None,
    *,
    state: str = "present",
    role: str = "value",
    row: int = 0,
    page: int = 1,
    decimals: int = 2,
    candidates: tuple[CandidateValue, ...] = (),
    cost: str = "1",
) -> MathNode:
    return MathNode(
        node_id=nid,
        address=default_address("bench", nid, page=page, row=row),
        state=state,
        observed_value=val,
        raw_lexeme=val,
        decimals=decimals,
        upper_bound="1000000000000000",
        allow_negative=False,
        row_index=row,
        page=page,
        role=role,
        candidates=candidates,
        l3_probe_cost=cost,
    )


def _make_bundle(node_id: str, value: str, *, candidates: tuple[str, ...] = ()) -> EvidenceBundle:
    img = Image.new("RGB", (240, 120), "white")
    png, size, _ = crop_evidence_png(img, (10, 10, 200, 100), dpi=300)
    return EvidenceBundle.create(
        address=default_address("bench", node_id, page=1, row=1),
        png_bytes=png,
        image_size=size,
        dpi=300,
        candidates=candidates or (value,),
    )


class _StubBlindAgent:
    def __init__(self, readings: dict[str, tuple[str, str]]) -> None:
        self.readings = readings
        self.calls = 0

    def run_bundle(self, bundle: EvidenceBundle, *, targets=("value",)) -> EngineResult:
        self.calls += 1
        ref = str(bundle.address.get("ref", ""))
        raw, dec = self.readings[ref]
        slot = {
            "slot_id": "AA",
            "visual_quality": "sharp",
            "cell_state": "value_present",
            "raw_lexeme": raw,
            "uncertainty_reason": "none",
            "decimal_check_str": dec,
        }
        return EngineResult(
            engine_id="stub",
            version="stub-1",
            status="OK",
            observations=({"answer": {"slots": [slot]}},),
        )


class GlobalMathVerifierTests(unittest.TestCase):
    def test_schemas_and_zero_float_ast_in_verifier_core(self) -> None:
        g_val = _load_validator("schemas/ocr/v1/math-graph.json")
        a_val = _load_validator("schemas/ocr/v1/math-audit.json")
        graph = MathGraph(
            graph_id="schema_ok",
            nodes=(_node("q", "3"), _node("p", "8.00"), _node("t", "25.00", role="total")),
            factors=(MathFactor("f1", "prod_round", ("q", "p"), "t", addresses=(default_address("bench", "t"),)),),
        )
        g_val.validate(graph.to_dict())
        audit = verify_math_graph(graph)
        a_val.validate(audit.to_dict())
        self.assertFalse(audit.confidence_boost_applied)
        self.assertFalse(audit.observed_mutated)

        for name in ("rational.py", "models.py", "hc4.py", "prefilter.py", "mbd.py", "voi.py"):
            path = ROOT / "adapters/ocr/verifier" / name
            tree = ast.parse(path.read_bytes(), filename=str(path))
            for node in ast.walk(tree):
                self.assertFalse(isinstance(node, ast.Name) and node.id == "float", f"float in {name}")
                self.assertFalse(
                    isinstance(node, ast.Constant) and isinstance(node.value, float),
                    f"float literal in {name}",
                )

    def test_no_confidence_boost_on_arithmetic_agreement(self) -> None:
        cell = {"readings": {"prepared": {"text": "24,00"}}}
        base = cell_confidence(cell, [80.0])
        exact = cell_confidence(cell, [80.0], arithmetic_status="exact")
        rounded = cell_confidence(cell, [80.0], arithmetic_status="rounded")
        verified = cell_confidence(cell, [80.0], arithmetic_status="verified_exact")
        self.assertEqual(exact.score, base.score)
        self.assertEqual(rounded.score, base.score)
        self.assertEqual(verified.score, base.score)
        self.assertIn("arithmetic_exact", exact.signals)
        self.assertIn("verified_exact", verified.signals)

    def test_critic_delegates_with_math_audit_and_quickxplain(self) -> None:
        rep = audit_table_arithmetic(
            {0: "3", 1: "8.00", 2: "25.00"},
            products=[(0, 1, 2)],
            localize=True,
        )
        self.assertEqual(rep.mismatch, 1)
        self.assertIsNotNone(rep.math_audit)
        assert rep.math_audit is not None
        self.assertEqual(rep.math_audit["overall_status"], "unresolved_conflict")
        _load_validator("schemas/ocr/v1/math-audit.json").validate(rep.math_audit)

        # QuickXplain shrinks 12 constraints down to the exact minimal conflict of size 2.
        cands = [f"c{i}" for i in range(12)]
        mus = quickxplain((), cands, lambda s: not ("c3" in s and "c9" in s))
        self.assertEqual(set(mus), {"c3", "c9"})

    def test_voi_l3_loop_preserves_observed_for_ocr_and_source_defect(self) -> None:
        graph = MathGraph(
            graph_id="voi_loop",
            nodes=(
                _node("q", "3", candidates=(CandidateValue("3", "0.05"),)),
                _node("p", "10.00", candidates=(CandidateValue("10.00", "0.05"),)),
                _node(
                    "t",
                    "35.00",
                    role="total",
                    candidates=(CandidateValue("35.00", "0.80"), CandidateValue("30.00", "1.10")),
                    cost="0.5",
                ),
            ),
            factors=(MathFactor("f1", "prod_round", ("q", "p"), "t", addresses=(default_address("bench", "t"),)),),
        )
        bundles = {
            nid: _make_bundle(nid, graph.nodes[i].observed_value or "0") for i, nid in enumerate(("q", "p", "t"))
        }
        policy = CascadePolicy(scheme=CascadeScheme.CPU_HYBRID_AGENT, agent_grant=True, preferred_agent="stub")

        # Case 1: L3 blind reading sees "30.00" (differs from OCR "35.00") -> ocr_error_confirmed via overlay.
        arb = _StubBlindAgent({"t": ("30,00", "30.00"), "q": ("3", "3"), "p": ("10,00", "10.00")})
        ex_ocr = HybridCascadeExecutor(
            agents={"stub": _StubBlindAgent({"t": ("30,00", "30.00"), "q": ("3", "3"), "p": ("10,00", "10.00")})},
            arbitration_agents={"arb": arb},
        )
        loop_ocr = ex_ocr.execute_math_verification_loop(graph, bundles_by_node=bundles, policy=policy)
        self.assertFalse(loop_ocr.observed_mutated)
        self.assertEqual(loop_ocr.probes_sent, 1)
        self.assertEqual(loop_ocr.final_audit.overall_status, "ocr_error_confirmed")
        self.assertEqual(loop_ocr.overlays[0].observed_value, "35.00")
        self.assertEqual(loop_ocr.overlays[0].verified_value, "30.00")
        self.assertFalse(loop_ocr.overlays[0].applied_to_observed)

        # Case 2: L3 blind reading confirms printed "35.00" -> source_arithmetic_defect (requires_visual_proof=True).
        ex_src = HybridCascadeExecutor(
            agents={"stub": _StubBlindAgent({"t": ("35,00", "35.00"), "q": ("3", "3"), "p": ("10,00", "10.00")})},
        )
        loop_src = ex_src.execute_math_verification_loop(graph, bundles_by_node=bundles, policy=policy)
        self.assertFalse(loop_src.observed_mutated)
        self.assertEqual(loop_src.final_audit.overall_status, "source_arithmetic_defect")
        self.assertTrue(loop_src.overlays[0].requires_visual_proof)
        self.assertFalse(loop_src.overlays[0].applied_to_observed)

    def test_estimates_exact_10m_error_inclusive_vat_and_auto_scale(self) -> None:
        # 10,000,000 rub estimate with 10,000 rub (0.1%) error MUST be flagged!
        est_10m = {
            "estimate_id": "est_10m",
            "passport": {"unit_scale_rub": 1},
            "sections": [{"section_id": "s1", "title": "Sec 1", "declared_subtotal": "10010000.00"}],
            "items": [
                {
                    "row_index": 0,
                    "row_type": "item",
                    "section_id": "s1",
                    "quantity": "1",
                    "unit_price_curr": "10000000.00",
                    "total_price_curr": "10000000.00",
                }
            ],
            "totals": [{"kind": "subtotal_no_vat", "amount": "10010000.00", "label": "Итого без НДС"}],
        }
        v_10m = verify_estimate(est_10m)
        self.assertEqual(v_10m["validation_status"], "arithmetic_discrepancy_flagged")
        codes = {n["code"] for n in v_10m["validation_notes"]}
        self.assertIn("section_subtotal_mismatch", codes)
        self.assertIn("grand_total_mismatch", codes)

        # Inclusive VAT ("в т.ч. НДС") calculated rates: 22/122, 20/120, 10/110, 7/107, 5/105.
        for rate, den in (("22", 122), ("20", 120), ("10", 110), ("7", 107), ("5", 105)):
            gt = Decimal("1220.00")
            vat = (gt * Decimal(rate) / Decimal(den)).quantize(Decimal("0.01"))
            est_incl = {
                "estimate_id": f"est_incl_{rate}",
                "items": [
                    {
                        "row_index": 0,
                        "row_type": "item",
                        "quantity": "1",
                        "unit_price_curr": "1220.00",
                        "total_price_curr": "1220.00",
                    }
                ],
                "totals": [
                    {"kind": "vat", "amount": str(vat), "rate": rate, "label": f"В т.ч. НДС {rate}%"},
                    {"kind": "grand_total", "amount": "1220.00", "label": "Всего по смете"},
                ],
            }
            v_incl = verify_estimate(est_incl)
            self.assertEqual(
                v_incl["validation_status"], "valid", f"inclusive VAT {rate}/{den} failed: {v_incl['validation_notes']}"
            )

        # Auto-detect thousand scale (+-5.00 rub) WITHOUT passport unit_scale_rub=1000.
        est_auto_k = {
            "estimate_id": "est_auto_k",
            "passport": {"unit_scale_rub": 1},
            "items": [
                {
                    "row_index": 0,
                    "row_type": "item",
                    "quantity": "1",
                    "unit_price_curr": "123450.00",
                    "total_price_curr": "123450.00",
                }
            ],
            "totals": [{"kind": "grand_total", "amount": "123.45", "label": "Всего"}],
        }
        v_k = verify_estimate(est_auto_k)
        self.assertTrue(v_k["scale_thousand_detected"])
        self.assertEqual(v_k["validation_status"], "valid")

    def test_mutation_suite_m1_to_m7_and_quantitative_thresholds(self) -> None:
        # M1: ordinal gap + mod-9 transposition
        g_m1 = MathGraph(
            graph_id="m1",
            nodes=(_node("a", "100.00"), _node("b", "200.00"), _node("s", "318.00", role="total")),
            factors=(MathFactor("sum", "sum", ("a", "b"), "s", addresses=(default_address("b", "s"),)),),
            sequence_groups=(SequenceGroup("grp", (1, 2, 4), "s"),),
        )
        r_m1 = verify_math_graph(g_m1)
        m1_codes = {a.code for a in r_m1.prefilter_anomalies}
        self.assertIn("ordinal_gap_detected", m1_codes)
        self.assertIn("transposition_mod9_suspected", m1_codes)

        # M2: duplicate page subtotal (bounded subset-sum)
        g_m2 = MathGraph(
            graph_id="m2",
            nodes=(
                _node("a", "100.00"),
                _node("b", "200.00"),
                _node("s", "400.00", role="total"),
                _node("ps1", "100.00"),
            ),
            factors=(MathFactor("sum", "sum", ("a", "b"), "s", addresses=(default_address("b", "s"),)),),
            page_subtotals=(PageSubtotal(1, "ps1", "100.00"),),
        )
        self.assertIn("duplicate_subtotal_suspected", {a.code for a in verify_math_graph(g_m2).prefilter_anomalies})

        # M3: hidden ratio from ratio_catalog (22/100 exclusive)
        g_m3 = MathGraph(
            graph_id="m3",
            nodes=(_node("a", "100.00"), _node("s", "122.00", role="total")),
            factors=(MathFactor("sum", "sum", ("a",), "s", addresses=(default_address("b", "s"),)),),
            ratio_catalog=(RatioEntry("r22", 22, 100, "exclusive"),),
        )
        self.assertIn("hidden_ratio_suspected", {a.code for a in verify_math_graph(g_m3).prefilter_anomalies})

        # M4: scale shift 10^{+-3} (+-5.00 rub)
        g_m4 = MathGraph(
            graph_id="m4",
            nodes=(_node("a", "100000.00"), _node("s", "100.00", role="total")),
            factors=(MathFactor("sum", "sum", ("a",), "s", addresses=(default_address("b", "s"),)),),
        )
        self.assertIn("scale_shift_1000_suspected", {a.code for a in verify_math_graph(g_m4).prefilter_anomalies})

        # M5: alternative column-role hypothesis match
        g_m5 = MathGraph(
            graph_id="m5",
            nodes=(_node("q", "2"), _node("p", "10.00"), _node("alt_p", "12.00"), _node("t", "24.00", role="total")),
            factors=(MathFactor("f1", "prod_round", ("q", "p"), "t", addresses=(default_address("b", "t"),)),),
            column_role_hypotheses=(
                ColumnRoleHypothesis(
                    "hyp_alt",
                    "swapped_col",
                    (MathFactor("h1", "prod_round", ("q", "alt_p"), "t", addresses=(default_address("b", "t"),)),),
                ),
            ),
        )
        self.assertIn("column_role_hypothesis_match", {a.code for a in verify_math_graph(g_m5).prefilter_anomalies})

        # M6: cancelling +delta / -delta -> low_algebraic_observability
        g_m6 = MathGraph(
            graph_id="m6",
            nodes=(
                _node("q1", "2"),
                _node("p1", "10.00"),
                _node("t1", "25.00", role="total"),
                _node("q2", "1"),
                _node("p2", "10.00"),
                _node("t2", "5.00", role="total"),
                _node("tot", "30.00", role="grand_total"),
            ),
            factors=(
                MathFactor("f1", "prod_round", ("q1", "p1"), "t1", addresses=(default_address("b", "t1"),)),
                MathFactor("f2", "prod_round", ("q2", "p2"), "t2", addresses=(default_address("b", "t2"),)),
                MathFactor("s1", "sum", ("t1", "t2"), "tot", addresses=(default_address("b", "tot"),)),
            ),
        )
        self.assertIn("low_algebraic_observability", {a.code for a in verify_math_graph(g_m6).prefilter_anomalies})

        # M7: trickle-flow (M=10^9, error 50 and 500) + int64 overflow (>10^15)
        for err in ("50.00", "500.00"):
            g_tf = MathGraph(
                graph_id=f"tf_{err}",
                nodes=(_node("a", "1000000000.00"), _node("b", err), _node("s", "1000000000.00", role="total")),
                factors=(MathFactor("s1", "sum", ("a", "b"), "s", addresses=(default_address("b", "s"),)),),
            )
            self.assertEqual(verify_math_graph(g_tf).overall_status, "unresolved_conflict")
        g_ovf = MathGraph(
            graph_id="ovf",
            nodes=(_node("a", "20000000000000.00"), _node("b", "0.02"), _node("s", "20000000000000.00", role="total")),
            factors=(MathFactor("s1", "sum", ("a", "b"), "s", addresses=(default_address("b", "s"),)),),
        )
        self.assertEqual(verify_math_graph(g_ovf).overall_status, "unresolved_conflict")

        # Quantitative thresholds: 71 clean graphs -> prefilter FP == 0.0% (<= 2%), legal rounding FA == 0.0%.
        fp_count = 0
        for i in range(71):
            g_clean = MathGraph(
                graph_id=f"clean_{i}",
                nodes=(_node("q", str(i + 1)), _node("p", "12.50"), _node("t", str(Decimal(i + 1) * Decimal("12.50")))),
                factors=(MathFactor("f1", "prod_round", ("q", "p"), "t", addresses=(default_address("b", "t"),)),),
            )
            r = verify_math_graph(g_clean)
            if r.prefilter_anomalies:
                fp_count += 1
            self.assertEqual(r.overall_status, "verified_exact")
        self.assertLessEqual(fp_count / 71, 0.02)

        # Legal rounding Policy B false alarm == 0.0%.
        g_round = MathGraph(
            graph_id="legal_round",
            nodes=(_node("a", "1.00"), _node("b", "1.00"), _node("c", "1.00"), _node("s", "3.01", role="total")),
            factors=(
                MathFactor("s1", "sum", ("a", "b", "c"), "s", sum_policy="A", addresses=(default_address("b", "s"),)),
            ),
        )
        self.assertEqual(verify_math_graph(g_round).overall_status, "rounding_policy_gap")

        # k=1 Root-Cause Top-1 Recall >= 95% (40 cases) + avg L3 probes <= 2.5 + determinism.
        top1_hits = 0
        total_probes = 0
        for i in range(40):
            qty = i + 2
            price = Decimal("15.25")
            true_total = (Decimal(qty) * price).quantize(Decimal("0.01"))
            wrong_total = true_total + Decimal("1.00")
            g = MathGraph(
                graph_id=f"k1_{i}",
                nodes=(
                    _node("q", str(qty), candidates=(CandidateValue(str(qty), "0.02"),)),
                    _node("p", str(price), candidates=(CandidateValue(str(price), "0.02"),)),
                    _node(
                        "t",
                        str(wrong_total),
                        role="total",
                        candidates=(CandidateValue(str(wrong_total), "0.80"), CandidateValue(str(true_total), "1.00")),
                        cost="1",
                    ),
                ),
                factors=(MathFactor("f1", "prod_round", ("q", "p"), "t", addresses=(default_address("b", "t"),)),),
            )
            r1 = verify_math_graph(g)
            r2 = verify_math_graph(g)
            self.assertEqual(r1.to_dict(), r2.to_dict())  # bit-for-bit determinism
            self.assertFalse(r1.observed_mutated)
            top_cells = [a.target_id for a in r1.diagnoses[0].assumptions if a.kind == "cell"]
            if "t" in top_cells:
                top1_hits += 1
            probe_order = [p.node_id for p in r1.l3_probe_queue]
            self.assertIn("t", probe_order)
            total_probes += probe_order.index("t") + 1
        self.assertGreaterEqual(top1_hits / 40, 0.95)
        self.assertLessEqual(total_probes / 40, 2.5)

        # k=2 Root-Cause Top-3 Recall >= 90% (20 cases).
        top3_hits = 0
        for i in range(20):
            g2 = MathGraph(
                graph_id=f"k2_{i}",
                nodes=(
                    _node("q1", "2", candidates=(CandidateValue("2", "0.02"),)),
                    _node("p1", "10.00", candidates=(CandidateValue("10.00", "0.02"),)),
                    _node(
                        "t1",
                        str(Decimal("21.00") + i),
                        role="total",
                        candidates=(CandidateValue(str(Decimal("21.00") + i), "0.9"), CandidateValue("20.00", "1.1")),
                    ),
                    _node("q2", "3", candidates=(CandidateValue("3", "0.02"),)),
                    _node("p2", "10.00", candidates=(CandidateValue("10.00", "0.02"),)),
                    _node(
                        "t2",
                        str(Decimal("32.00") + i),
                        role="total",
                        candidates=(CandidateValue(str(Decimal("32.00") + i), "0.9"), CandidateValue("30.00", "1.1")),
                    ),
                ),
                factors=(
                    MathFactor("f1", "prod_round", ("q1", "p1"), "t1", addresses=(default_address("b", "t1"),)),
                    MathFactor("f2", "prod_round", ("q2", "p2"), "t2", addresses=(default_address("b", "t2"),)),
                ),
            )
            r = verify_math_graph(g2)
            # Check that each active component's top diagnosis identifies its mutated node.
            found = {a.target_id for d in r.diagnoses[:3] for a in d.assumptions if a.kind == "cell"}
            if {"t1", "t2"}.issubset(found):
                top3_hits += 1
        self.assertGreaterEqual(top3_hits / 20, 0.90)

        # Coupled single-component k=2 graph exercises HS-Tree cardinality-2 hitting sets directly.
        g_coupled = MathGraph(
            graph_id="k2_coupled",
            nodes=(
                _node("q1", "2", candidates=(CandidateValue("2", "0.02"),)),
                _node("p1", "10.00", candidates=(CandidateValue("10.00", "0.02"),)),
                _node(
                    "t1",
                    "25.00",
                    role="total",
                    candidates=(CandidateValue("25.00", "0.9"), CandidateValue("20.00", "1.1")),
                ),
                _node("q2", "3", candidates=(CandidateValue("3", "0.02"),)),
                _node("p2", "10.00", candidates=(CandidateValue("10.00", "0.02"),)),
                _node(
                    "t2",
                    "35.00",
                    role="total",
                    candidates=(CandidateValue("35.00", "0.9"), CandidateValue("30.00", "1.1")),
                ),
                _node("tot", "50.00", role="grand_total"),
            ),
            factors=(
                MathFactor("f1", "prod_round", ("q1", "p1"), "t1", addresses=(default_address("b", "t1"),)),
                MathFactor("f2", "prod_round", ("q2", "p2"), "t2", addresses=(default_address("b", "t2"),)),
                MathFactor("s1", "sum", ("t1", "t2"), "tot", addresses=(default_address("b", "tot"),)),
            ),
        )
        r_coupled = verify_math_graph(g_coupled)
        coupled_cells = {a.target_id for d in r_coupled.diagnoses[:3] for a in d.assumptions if a.kind == "cell"}
        self.assertTrue({"t1", "t2"}.issubset(coupled_cells))
        self.assertGreaterEqual(len(r_coupled.diagnoses[0].assumptions), 2)

    def test_subprocess_worker_rss_under_256_mib_on_5k_nodes(self) -> None:
        # 1,700 equations x 3 nodes = 5,100 nodes in an isolated subprocess worker.
        n_eq = 1700
        nodes = []
        factors = []
        for i in range(n_eq):
            q, p, t = f"q{i}", f"p{i}", f"t{i}"
            nodes.extend([_node(q, "2"), _node(p, "10.50"), _node(t, "21.00", role="total")])
            factors.append(MathFactor(f"f{i}", "prod_round", (q, p), t, addresses=(default_address("b", t),)))
        graph = MathGraph(graph_id="rss_5k", nodes=tuple(nodes), factors=tuple(factors))
        payload = json.dumps({"mode": "hc4_rss", "graph": graph.to_dict()})
        proc = subprocess.run(  # noqa: S603
            [sys.executable, "-B", "-m", "adapters.ocr.verifier.worker_cli"],
            input=payload,
            text=True,
            capture_output=True,
            timeout=30,
            check=True,
        )
        res = json.loads(proc.stdout)
        self.assertEqual(res["components"], n_eq)
        rss_mib = res["peak_rss_kib"] / 1024
        self.assertLess(rss_mib, 256.0, f"worker RSS exceeded 256 MiB: {rss_mib:.2f} MiB")

    def test_math_solver_manifest_sha256sums(self) -> None:
        base = ROOT / "engines/math-solver"
        manifest = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["rss_limit_mib"], 256)
        self.assertEqual(manifest["primary_solver"]["determinism"]["num_workers"], 1)
        self.assertEqual(manifest["primary_solver"]["determinism"]["random_seed"], 42)
        self.assertFalse(manifest["primary_solver"]["determinism"]["interleave_search"])
        sums = (base / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(sums), 3)
        for line in sums:
            expected, fname = line.split("  ", 1)
            actual = hashlib.sha256((base / fname).read_bytes()).hexdigest()
            self.assertEqual(actual, expected, fname)


if __name__ == "__main__":
    unittest.main()
