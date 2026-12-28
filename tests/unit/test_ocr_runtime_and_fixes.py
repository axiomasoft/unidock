"""Focused unit tests for ModelBundleLoader, ManifestOnnxRuntime, cascade, pipeline & solver fixes."""

from __future__ import annotations

import hashlib
import json
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

from adapters.ocr.assembly.page_blocks import _group_ocr_lines, assemble_pdf_page_blocks
from adapters.ocr.cascade.cascade import CascadePolicy, CascadeScheme
from adapters.ocr.cascade.evidence import EvidenceBundle, crop_evidence_png
from adapters.ocr.cascade.hybrid_runner import HybridCascadeExecutor
from adapters.ocr.cascade.post_calibration import BetaCalibrator, TreeEnsembleMetaScorer
from adapters.ocr.cascade.scoring import load_scoring_artifacts
from adapters.ocr.engines.critic_v2 import MultiTaskCellCriticV2Model
from adapters.ocr.engines.manifest_onnx import ManifestOnnxRuntime
from adapters.ocr.engines.model_loader import (
    ModelBundleLoader,
    ModelLoadError,
    ModelLoadPolicy,
)
from adapters.ocr.engines.registry import EngineRequest, EngineResult, default_registry
from adapters.ocr.pipeline.incremental import AnchorRecord, GraphLink, InMemoryPageSummaryStore
from adapters.ocr.pipeline.page_order import (
    _refine_open_path_2opt,
    solve_mwfas_lr_reach_rank,
)
from adapters.ocr.verifier.models import MathFactor, MathGraph, MathNode, default_address
from adapters.ocr.verifier.solver_worker import detect_available_backends, solve_component
from adapters.providers.billing import USD8Wallet
from adapters.providers.models import AgentProvenance, AgentResponse
from adapters.wire import encode, sha
from ops.scratch import Scratch


def _publish_version(
    root: Path,
    *,
    engine: str,
    task: str,
    admission: str,
    files: dict[str, bytes],
) -> str:
    manifest = {
        "v": 1,
        "engine": engine,
        "task": task,
        "contract": {"operation": task, "input": "RGB8", "schema": 1, "output": task},
        "lineage": f"{engine}-{task}-v1",
        "license": "Apache-2.0",
        "source": "unit-test",
        "parents": [],
        "run": None,
        "admission": admission,
        "files": {name: sha(raw) for name, raw in files.items()},
    }
    raw_manifest = encode(manifest)
    ver_sha = sha(raw_manifest)
    folder = root / "models" / engine / task / ver_sha
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "manifest.json").write_bytes(raw_manifest)
    for name, raw in files.items():
        (folder / name).write_bytes(raw)
    return ver_sha


def _make_sample_image() -> Image.Image:
    im = Image.new("RGB", (240, 120), "white")
    draw = ImageDraw.Draw(im)
    draw.rectangle((10, 10, 220, 100), outline="black", width=2)
    return im


def _disputed_records() -> list[dict]:
    return [
        {"kind": "region", "status": "OK", "gaps": []},
        {"kind": "word", "profile": "prepared", "text": "20,0", "confidence": "80.0"},
        {"kind": "word", "profile": "ocr", "text": "20,00", "confidence": "75.0"},
        {
            "kind": "cell",
            "rows": [0, 1],
            "columns": [0, 1],
            "box": [10, 10, 160, 70],
            "readings": {
                "prepared": {"words": [2], "text": "20,0"},
                "ocr": {"words": [3], "text": "20,00"},
            },
            "conflict": True,
        },
    ]


class ModelBundleLoaderTests(unittest.TestCase):
    def _build_full_registry(self, root: Path, *, admission: str = "reviewed-shadow", epoch: int = 2) -> dict:
        model = MultiTaskCellCriticV2Model()
        critic_files = {
            "critic_v2.weights.bin": model.to_canonical_bytes(),
            "critic_v2.manifest.json": (json.dumps(model.metadata_dict(), sort_keys=True) + "\n").encode("utf-8"),
        }
        v_critic = _publish_version(
            root, engine="multitask-critic", task="critic_v2", admission=admission, files=critic_files
        )
        scorer_doc = TreeEnsembleMetaScorer(
            model_sha="a" * 64,
            backend="pure_python_gbdt",
            feature_names=("mean_word_conf",),
            init_score=0.0,
            trees=({"leaf_value": 0.4},),
        ).to_dict()
        cal_doc = BetaCalibrator(a=1.1, b=0.9, c=0.05).to_dict()
        aux_files = {
            "tsr_edge_model.json": json.dumps({"schema": "tsr-edge/1", "weights": [0.1] * 14}).encode("utf-8"),
            "meta_scorer.json": json.dumps(scorer_doc, sort_keys=True).encode("utf-8"),
            "post_calibrator.json": json.dumps(cal_doc, sort_keys=True).encode("utf-8"),
            "certificates.json": json.dumps({"strata": {}}).encode("utf-8"),
            "cascade_calibration.json": json.dumps({"threshold": 0.85}).encode("utf-8"),
        }
        v_aux = _publish_version(root, engine="cascade-cal", task="calibrate", admission=admission, files=aux_files)
        state = {
            "v": 1,
            "catalog_epoch": epoch,
            "datasets": {},
            "catalog": {
                "critic_v2": {"engine": "multitask-critic", "task": "critic_v2", "version": v_critic},
                "cascade_cal": {"engine": "cascade-cal", "task": "calibrate", "version": v_aux},
            },
        }
        (root / "state.json").write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        return state

    def test_valid_bundle_loads_and_wires_registry_and_scoring(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp) / "reg"
            root.mkdir()
            self._build_full_registry(root, admission="human-gold-reviewed", epoch=3)
            loader = ModelBundleLoader(
                root,
                policy=ModelLoadPolicy(
                    min_catalog_epoch=3,
                    required_artifacts=frozenset(
                        {
                            "critic_v2.weights.bin",
                            "critic_v2.manifest.json",
                            "tsr_edge_model.json",
                            "meta_scorer.json",
                            "post_calibrator.json",
                            "certificates.json",
                            "cascade_calibration.json",
                        }
                    ),
                ),
            )
            bundle = loader.load_bundle()
            self.assertEqual(bundle.catalog_epoch, 3)
            self.assertIsInstance(bundle.critic_v2, MultiTaskCellCriticV2Model)
            self.assertIsNotNone(bundle.tsr_edge_model)
            self.assertIsNotNone(bundle.certificates)
            self.assertIsNotNone(bundle.cascade_calibration)

            reg = default_registry(model_bundle=bundle)
            critic_eng = reg.require("multitask_critic_v2")
            res = critic_eng.run(EngineRequest("s", 1, None, 300, None, _make_sample_image()))
            self.assertEqual(res.status, "OK")

            meta_scorer, post_cal = load_scoring_artifacts(bundle)
            self.assertIsInstance(meta_scorer, TreeEnsembleMetaScorer)
            self.assertIsInstance(post_cal, BetaCalibrator)

    def test_rejects_sha_mismatch_revoked_unapproved_epoch_and_traversal(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp) / "reg"
            root.mkdir()
            state = self._build_full_registry(root, admission="reviewed-shadow", epoch=2)

            # Catalog epoch below minimum rejected.
            with self.assertRaisesRegex(ModelLoadError, "catalog_epoch_rejected"):
                ModelBundleLoader(root, policy=ModelLoadPolicy(min_catalog_epoch=5)).load_bundle()

            # Revoked version in state.json rejected.
            rev_state = {**state, "revoked_versions": ["critic_v2"]}
            (root / "state.json").write_text(json.dumps(rev_state), encoding="utf-8")
            with self.assertRaisesRegex(ModelLoadError, "version_revoked"):
                ModelBundleLoader(root).load_bundle()
            (root / "state.json").write_text(json.dumps(state), encoding="utf-8")

            # Path traversal in catalog engine rejected.
            bad_state = json.loads(json.dumps(state))
            bad_state["catalog"]["critic_v2"]["engine"] = "../escape"
            (root / "state.json").write_text(json.dumps(bad_state), encoding="utf-8")
            with self.assertRaisesRegex(ModelLoadError, "unsafe_engine"):
                ModelBundleLoader(root).load_bundle()
            (root / "state.json").write_text(json.dumps(state), encoding="utf-8")

            # SHA-256 mismatch rejected.
            v_sha = state["catalog"]["critic_v2"]["version"]
            wpath = root / "models" / "multitask-critic" / "critic_v2" / v_sha / "critic_v2.weights.bin"
            wpath.write_bytes(b"\x00" * len(wpath.read_bytes()))
            with self.assertRaisesRegex(ModelLoadError, "sha256_mismatch"):
                ModelBundleLoader(root).load_bundle()

            # Unapproved admission rejected by default, permitted with shadow policy.
            root_syn = Path(tmp) / "reg_syn"
            root_syn.mkdir()
            self._build_full_registry(root_syn, admission="synthetic-shadow", epoch=1)
            with self.assertRaisesRegex(ModelLoadError, "admission_rejected"):
                ModelBundleLoader(root_syn).load_bundle()
            syn_bundle = ModelBundleLoader(root_syn, policy=ModelLoadPolicy(allow_synthetic_shadow=True)).load_bundle()
            self.assertIsNotNone(syn_bundle.critic_v2)


class ManifestOnnxRuntimeTests(unittest.TestCase):
    def test_rejects_weights_path_escape(self) -> None:
        with Scratch() as tmp:
            base = Path(tmp) / "eng"
            weights = Path(tmp) / "weights"
            base.mkdir()
            weights.mkdir()
            spec = {"model_id": "m1", "weights": {"filename": "../escape.onnx", "sha256": None}}
            m_bytes = json.dumps({"models": ["m1.json"]}).encode("utf-8")
            s_bytes = json.dumps(spec).encode("utf-8")
            (base / "manifest.json").write_bytes(m_bytes)
            (base / "m1.json").write_bytes(s_bytes)
            sums = (
                f"{hashlib.sha256(m_bytes).hexdigest()}  manifest.json\n"
                f"{hashlib.sha256(s_bytes).hexdigest()}  m1.json\n"
            )
            (base / "SHA256SUMS").write_text(sums, encoding="utf-8")

            class _FakeOrt:
                pass

            rt = ManifestOnnxRuntime(base_dir=base, weights_dir=weights, ort_module=_FakeOrt())
            with self.assertRaisesRegex(ValueError, "unsafe_weights_path"):
                rt.create_session("m1")


class HybridCascadeFixesTests(unittest.TestCase):
    def test_facade_dispatch_uses_to_artifact_observation_first_and_grc(self) -> None:
        calls: list[dict] = []

        class _MockFacade:
            wallet = None

            def execute(self, task_id, artifact, *, targets=("value",), constraints=None, **kwargs):
                calls.append({"task_id": task_id, "artifact": artifact, "targets": targets, "constraints": constraints})
                return AgentResponse(
                    status="OK",
                    data={
                        "slots": [
                            {
                                "slot_id": targets[0],
                                "visual_quality": "sharp",
                                "cell_state": "value_present",
                                "raw_lexeme": "20,00",
                                "uncertainty_reason": "none",
                                "decimal_check_str": "20.00",
                            }
                        ]
                    },
                    provenance=AgentProvenance(
                        driver="mock",
                        profile_id="agy",
                        model="m1",
                        model_family="mock",
                        reported_model="m1",
                        latency_ms=7,
                    ),
                )

        img = _make_sample_image()
        wallet = USD8Wallet(200_000)
        ex = HybridCascadeExecutor(agents={}, facade=_MockFacade(), wallet=wallet, default_call_cost_usd8=10_000)

        # Single dispatch through facade preserves extra_pngs via bundle.to_artifact().
        png, size, _ = crop_evidence_png(img, (10, 10, 120, 60), dpi=300)
        b_extra = EvidenceBundle.create(
            address={"page": 1, "source_sha": "a" * 64},
            png_bytes=png,
            image_size=size,
            dpi=300,
            extra_pngs=(png,),
            slot_map={"AB": {"slot_idx": 0}},
        )
        st, ms, _meta, _gaps = ex._dispatch_bundle(b_extra, "agy")
        self.assertEqual((st, ms), ("OK", 7))
        self.assertEqual(calls[0]["task_id"], "observation_first")
        self.assertEqual(calls[0]["targets"], ("AB",))
        self.assertEqual(len(calls[0]["artifact"].images), 2)

        # GRC k=3 routes through facade (not skipped when agents={}).
        calls.clear()
        rep = ex.execute_page(
            _disputed_records(),
            page_image=img,
            policy=CascadePolicy(scheme=CascadeScheme.CPU_HYBRID_AGENT, agent_grant=True, preferred_agent="agy"),
            arithmetic_checks={0: "mismatch"},
        )
        self.assertEqual(len(calls), 3)
        self.assertEqual(rep.escalations_sent, 3)
        self.assertEqual(wallet.held_usd8(), 0)

    def test_missing_slots_fail_closed_and_error_releases_wallet(self) -> None:
        img = _make_sample_image()

        # 1. OK without structured observation_first slots MUST fail closed (never bypass arbitration).
        class _UnstructuredAgent:
            def run_bundle(self, bundle, *, targets=("value",), response_mode="observation_first"):
                return EngineResult("agy", "m", "OK", observations=({"answer": {"text": "20,00"}},), elapsed_ms=3)

        wallet_ok = USD8Wallet(100_000)
        ex_unstruct = HybridCascadeExecutor(
            agents={"agy": _UnstructuredAgent()}, wallet=wallet_ok, default_call_cost_usd8=10_000
        )
        rep = ex_unstruct.execute_page(
            _disputed_records(),
            page_image=img,
            policy=CascadePolicy(scheme=CascadeScheme.CPU_HYBRID_AGENT, agent_grant=True, preferred_agent="agy"),
        )
        self.assertEqual(rep.escalations_resolved, 0)
        self.assertEqual(rep.escalations_failed, 1)
        self.assertEqual(rep.decisions[0].action, "gap")
        self.assertEqual(rep.decisions[0].reason, "missing_observation_slots")

        # 2. Non-OK / non-TIMEOUT error releases wallet reservation so held_usd8 == 0 and funds return.
        class _ErrAgent:
            def run_bundle(self, bundle, *, targets=("value",), response_mode="observation_first"):
                return EngineResult("agy", "m", "PROVIDER_ERROR", gaps=("provider_error",), elapsed_ms=2)

        wallet_err = USD8Wallet(100_000)
        ex_err = HybridCascadeExecutor(agents={"agy": _ErrAgent()}, wallet=wallet_err, default_call_cost_usd8=10_000)
        rep_err = ex_err.execute_page(
            _disputed_records(),
            page_image=img,
            policy=CascadePolicy(scheme=CascadeScheme.CPU_HYBRID_AGENT, agent_grant=True, preferred_agent="agy"),
        )
        self.assertEqual(rep_err.decisions[0].action, "gap")
        self.assertEqual(wallet_err.held_usd8(), 0)
        self.assertEqual(wallet_err.committed_usd8("primary"), 0)
        self.assertEqual(wallet_err.remaining_usd8("primary"), wallet_err.primary_limit_usd8)


class PipelineAssemblySolverFixesTests(unittest.TestCase):
    def test_page_order_2opt_preserves_neighbor_edges_and_mwfas_fast(self) -> None:
        # Path [1, 2, 3, 4]: (1->2)=10, (2->3)=1, (3->4)=10, (3->2)=2, (1->3)=0, (2->4)=0.
        # Swapping (2, 3) increases middle edge 1->2 but destroys (1->2)+(3->4)=20!
        edges = {(1, 2): 10.0, (2, 3): 1.0, (3, 4): 10.0, (3, 2): 2.0}
        out = _refine_open_path_2opt([1, 2, 3, 4], edges)
        self.assertEqual(out, [1, 2, 3, 4])

        # O(N^2) MWFAS on 60-node chain with one back-edge runs cleanly and deterministically.
        n = 60
        nodes = list(range(1, n + 1))
        chain_edges = {(i, i + 1): 5.0 for i in range(1, n)}
        chain_edges[(n, 1)] = 0.5
        order, removed = solve_mwfas_lr_reach_rank(nodes, chain_edges)
        self.assertEqual(len(order), n)
        self.assertIn((n, 1), removed)

    def test_page_blocks_preserves_tall_earlier_column_and_caches_device(self) -> None:
        # Left tall column (x=0..100, y=0..60000), short right header (x=200..300, y=5000..15000),
        # then continuation of left column at y=65000..75000.
        lines = [
            ("left1", [0.0, 0.0, 100.0, 60000.0]),
            ("right1", [250000.0, 5000.0, 350000.0, 15000.0]),
            ("left2", [0.0, 65000.0, 100.0, 75000.0]),
        ]
        groups = _group_ocr_lines(lines, w_mpt=600000.0)
        texts = [sorted(t for t, _ in g) for g in groups]
        self.assertIn(["left1", "left2"], texts)

        rows = [
            {"kind": "region", "crop": [0, 0, 595, 842], "unit": "1", "rotate": 0, "gaps": [], "profiles": {}},
            {"kind": "table"},
            {
                "kind": "cell",
                "rows": [0, 1],
                "columns": [0, 1],
                "pdf_mpt": [[0, 0], [100000, 0], [100000, 20000], [0, 20000]],
                "readings": {"prepared": {"words": [], "text": "1"}},
            },
            {
                "kind": "cell",
                "rows": [0, 1],
                "columns": [1, 2],
                "pdf_mpt": [[100000, 0], [200000, 0], [200000, 20000], [100000, 20000]],
                "readings": {"prepared": {"words": [], "text": "2"}},
            },
        ]
        with patch(
            "adapters.ocr.assembly.page_blocks_geom.device",
            wraps=__import__("adapters.ocr.geometry.affine", fromlist=["device"]).device,
        ) as spy_dev:
            assemble_pdf_page_blocks(rows, page_no=1, w_mpt=595000.0, h_mpt=842000.0)
        self.assertEqual(spy_dev.call_count, 1)

    def test_incremental_diamond_dag_linear_time_and_cycle_detected(self) -> None:
        store = InMemoryPageSummaryStore()
        method = "a" * 64
        layers = 32
        anchors = [AnchorRecord("s", "a0", "p0", 0, {})]
        links: list[GraphLink] = []
        for i in range(layers):
            anchors.extend(
                [
                    AnchorRecord("s", f"b{i}", f"pb{i}", 0, {}),
                    AnchorRecord("s", f"c{i}", f"pc{i}", 0, {}),
                    AnchorRecord("s", f"a{i + 1}", f"pa{i + 1}", 0, {}),
                ]
            )
            links.extend(
                [
                    GraphLink("s", f"a{i}", "s", f"b{i}", "continuation_of", method, 1.0),
                    GraphLink("s", f"a{i}", "s", f"c{i}", "continuation_of", method, 1.0),
                    GraphLink("s", f"b{i}", "s", f"a{i + 1}", "continuation_of", method, 1.0),
                    GraphLink("s", f"c{i}", "s", f"a{i + 1}", "continuation_of", method, 1.0),
                ]
            )
        store.register_anchors(anchors)
        store.commit_links(links)
        t0 = time.monotonic()
        walk = store.traverse_links_cycle_safe("s", "a0", "continuation_of", max_depth=2048)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.5)
        self.assertFalse(any(cyc for _, _, cyc in walk))
        self.assertEqual(len(walk), 1 + 3 * layers)

        # Adding back-edge triggers cycle detection cleanly.
        store.commit_links([GraphLink("s", f"a{layers}", "s", "a0", "continuation_of", method, 1.0)])
        walk_cyc = store.traverse_links_cycle_safe("s", "a0", "continuation_of", max_depth=2048)
        self.assertTrue(any(ref == "a0" and cyc for ref, _, cyc in walk_cyc))

    def test_solver_worker_fails_closed_on_unimplemented_scip(self) -> None:
        self.assertFalse(detect_available_backends()["scip_exact"])
        graph = MathGraph(
            graph_id="vipr_fail",
            nodes=(
                MathNode("a", default_address("t", "a"), "present", "1"),
                MathNode("b", default_address("t", "b"), "present", "2"),
                MathNode("c", default_address("t", "c"), "present", "5"),
            ),
            factors=(MathFactor("f1", "sum", ("a", "b"), "c", signs=(1, 1)),),
        )
        with self.assertRaisesRegex(NotImplementedError, "scip_exact_backend_not_implemented"):
            solve_component(graph, ("f1",), ("a", "b", "c"), require_vipr=True)


if __name__ == "__main__":
    unittest.main()
