"""Unit tests for two-pass formula line grouping and fail-closed ModelBundleLoader cascade wiring."""

from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path

from adapters.common.bbox import group_boxes_into_lines
from adapters.ocr.cascade.hybrid_runner import HybridCascadeExecutor
from adapters.ocr.detection.ink_assign import Token
from adapters.ocr.detection.milp.milp_tiling import FusionWeights
from adapters.ocr.detection.table_orchestrator import TableDetectionOrchestrator, detect_borderless_band
from adapters.ocr.engines.critic_v2 import MultiTaskCellCriticV2Model
from adapters.ocr.engines.model_loader import ModelBundleLoader, ModelLoadError, ModelLoadPolicy
from adapters.ocr.engines.tools_config import ToolsConfig, ToolSwitch
from ops.scratch import Scratch


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _build_temp_registry(root: Path, *, admission: str = "reviewed-shadow") -> tuple[Path, str, str]:
    model = MultiTaskCellCriticV2Model()
    w_bytes = model.to_canonical_bytes()
    m_bytes = (json.dumps(model.metadata_dict(), sort_keys=True, indent=2) + "\n").encode("utf-8")
    tsr_doc = {
        "schema": "tsr-edge-model/1",
        "classifier": {
            "weights": [0.1] * 14,
            "bias": -0.75,
        },
    }
    tsr_bytes = (json.dumps(tsr_doc, sort_keys=True, indent=2) + "\n").encode("utf-8")

    files = {
        "critic_v2.weights.bin": w_bytes,
        "critic_v2.manifest.json": m_bytes,
        "tsr_edge_model.json": tsr_bytes,
    }
    manifest_obj = {
        "v": 1,
        "engine": "multitask-critic",
        "task": "critic_v2",
        "admission": admission,
        "files": {k: _sha(v) for k, v in files.items()},
    }
    manifest_bytes = (json.dumps(manifest_obj, sort_keys=True, indent=2) + "\n").encode("utf-8")
    ver = _sha(manifest_bytes)
    vdir = root / "models" / "multitask-critic" / "critic_v2" / ver
    vdir.mkdir(parents=True, exist_ok=True)
    for name, raw in files.items():
        (vdir / name).write_bytes(raw)
    (vdir / "manifest.json").write_bytes(manifest_bytes)

    state = {
        "v": 1,
        "catalog_epoch": 2,
        "catalog": {
            "critic_v2-tuned": {
                "engine": "multitask-critic",
                "task": "critic_v2",
                "version": ver,
            }
        },
    }
    (root / "state.json").write_text(json.dumps(state, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return vdir, ver, model.sha256()


class LineGroupingAndBundleWiringTests(unittest.TestCase):
    def test_group_boxes_into_lines_keeps_small_operators_on_formula_row(self) -> None:
        items = [
            ("81,25", (10, 10, 45, 24)),
            ("*", (50, 13, 56, 17)),  # short operator near top-mid
            ("2", (60, 10, 68, 24)),
            ("-", (72, 16, 78, 18)),  # tiny minus bar
            ("3,8", (82, 10, 102, 24)),
            ("(7,7", (10, 32, 36, 46)),
            ("+", (42, 37, 48, 42)),  # short plus sign on row 2
            ("1,1)", (54, 32, 82, 46)),
        ]
        lines = group_boxes_into_lines(items, lambda it: it[1])
        self.assertEqual(len(lines), 2)
        self.assertEqual(" ".join(t for t, _ in lines[0]), "81,25 * 2 - 3,8")
        self.assertEqual(" ".join(t for t, _ in lines[1]), "(7,7 + 1,1)")

    def test_model_bundle_loader_wires_into_hybrid_executor_and_orchestrator(self) -> None:
        with Scratch() as work_dir:
            root = Path(work_dir) / "reg"
            root.mkdir(parents=True, exist_ok=True)
            _vdir, _ver, w_sha = _build_temp_registry(root)
            cfg = ToolsConfig(tesseract=ToolSwitch(enabled=True), multitask_critic_v2=ToolSwitch(enabled=True))
            _exec, registry, _pol = HybridCascadeExecutor.from_tools_config(
                cfg,
                registry_root=root,
                model_load_policy=ModelLoadPolicy(
                    require_non_empty_catalog=True,
                    required_artifacts=frozenset({"critic_v2.weights.bin", "tsr_edge_model.json"}),
                ),
                catalog_keys=("critic_v2-tuned",),
            )
            eng = registry.get("multitask_critic_v2")
            self.assertIsNotNone(eng)
            self.assertTrue(eng.spec.enabled)

            bundle = ModelBundleLoader(root).load_bundle(catalog_keys=("critic_v2-tuned",))
            self.assertEqual(bundle.critic_v2.sha256(), w_sha)
            orch = TableDetectionOrchestrator.from_model_bundle(bundle)
            self.assertEqual(len(orch.fusion_weights.edge_weights or ()), 14)
            self.assertAlmostEqual(orch.fusion_weights.edge_bias, -0.75)

    def test_model_bundle_loader_fails_closed_on_tamper_and_admission(self) -> None:
        with Scratch() as work_dir:
            root = Path(work_dir) / "reg"
            root.mkdir(parents=True, exist_ok=True)
            vdir, _ver, _w_sha = _build_temp_registry(root, admission="synthetic-shadow")
            cfg = ToolsConfig(tesseract=ToolSwitch(enabled=True), multitask_critic_v2=ToolSwitch(enabled=True))
            # An interrupted stage cannot silently disable the configured local models.
            with self.assertRaisesRegex(ModelLoadError, "empty_registry_catalog"):
                HybridCascadeExecutor.from_tools_config(cfg, registry_root=root)

            # Even an active version must pass admission and integrity checks.
            path = root / "state.json"
            state = json.loads(path.read_bytes())
            state["rollouts"] = {"critic_v2": dict(stage="promoted", candidate_sha=_ver, active_sha=_ver)}
            path.write_text(json.dumps(state), encoding="utf-8")
            with self.assertRaisesRegex(ModelLoadError, "admission_rejected"):
                HybridCascadeExecutor.from_tools_config(cfg, registry_root=root)

            # Tampering weights triggers SHA-256 mismatch even with allow_synthetic_shadow=True.
            w_path = vdir / "critic_v2.weights.bin"
            raw = bytearray(w_path.read_bytes())
            raw[0] ^= 0xFF
            w_path.write_bytes(bytes(raw))
            with self.assertRaisesRegex(ModelLoadError, "sha256_mismatch"):
                HybridCascadeExecutor.from_tools_config(
                    cfg,
                    registry_root=root,
                    model_load_policy=ModelLoadPolicy(allow_synthetic_shadow=True),
                )

    def test_borderless_band_rejects_collapsed_mega_grid(self) -> None:
        # 10 rows with a wide banner line across the bottom simulating a collapsed prose block
        tokens: list[Token] = []
        tid = 0
        for r in range(10):
            y0 = 20.0 + r * 22.0
            y1 = y0 + 14.0
            if r < 2:
                tokens.append(Token(tid, (20.0, y0, 80.0, y1), f"A{r}"))
                tid += 1
                tokens.append(Token(tid, (260.0, y0, 420.0, y1), f"B{r}"))
                tid += 1
            else:
                tokens.append(Token(tid, (20.0, y0, 480.0, y1), f"long prose line {r}"))
                tid += 1
        xs, ys, cells, _diag = detect_borderless_band(tokens, (0.0, 0.0, 500.0, 300.0))
        self.assertEqual((xs, ys, cells), ([], [], []))

    def test_fusion_weights_validates_dim_and_finiteness(self) -> None:
        with self.assertRaises(ValueError):
            FusionWeights.from_tsr_edge_model({"weights": [0.1] * 3, "bias": 0.0})
        with self.assertRaises(ValueError):
            FusionWeights.from_tsr_edge_model({"weights": [float("nan")] * 14, "bias": 0.0})
        fw = FusionWeights.from_tsr_edge_model({"weights": [0.2] * 14, "bias": -1.0})
        self.assertEqual(len(fw.edge_weights or ()), 14)
        self.assertEqual(fw.edge_bias, -1.0)


if __name__ == "__main__":
    unittest.main()
