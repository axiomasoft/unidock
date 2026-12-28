"""Unit tests for unified per-tool ON/OFF ToolsConfig and loopback GPU worker."""

from __future__ import annotations

import importlib.util
import threading
import unittest
from pathlib import Path

from PIL import Image

from adapters.ocr.cascade.cascade import CascadeScheme
from adapters.ocr.engines.registry import DeepSeekGpuEngine, EngineRequest, VlmGpuEngine
from adapters.ocr.engines.tools_config import ToolsConfig, parse_bool
from ops.scratch import Scratch

ROOT = Path(__file__).resolve().parents[2]


def _load_serve():
    spec = importlib.util.spec_from_file_location("deepseek_ocr_serve_test", ROOT / "engines/deepseek-ocr/serve.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_vlm_gpu_serve():
    spec = importlib.util.spec_from_file_location("vlm_gpu_serve_test", ROOT / "engines/vlm-gpu/serve.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ToolsConfigTests(unittest.TestCase):
    def test_defaults_all_disabled_fail_closed(self) -> None:
        cfg = ToolsConfig()
        summary = cfg.summary()
        self.assertTrue(summary)
        self.assertTrue(all(v is False for v in summary.values()), summary)
        self.assertEqual(cfg.cascade_scheme, CascadeScheme.CPU_ONLY)
        self.assertFalse(cfg.agent_grant)

    def test_example_json_loads_cleanly_and_all_disabled(self) -> None:
        cfg = ToolsConfig.from_file(ROOT / "deploy/tools.example.json")
        self.assertTrue(all(v is False for v in cfg.summary().values()))
        self.assertEqual(cfg.to_dict()["schema"], "tools-config/2")
        self.assertIsNotNone(cfg.agent_bundle)
        self.assertTrue(all(not p.enabled for p in cfg.agent_bundle.profiles.values()))

    def test_from_env_overrides_and_policy_gating(self) -> None:
        cfg = ToolsConfig.from_env(
            {
                "FS_CASCADE_SCHEME": "gpu-hybrid",
                "FS_TOOL_VLM_GPU_ENABLED": "true",
                "FS_TOOL_VLM_GPU_ENDPOINT": "http://127.0.0.1:8091/v1/ocr",
                "FS_AGENT_GRANT": "true",
                "FS_AGENT_ROUTE": "codex",
                "FS_TOOL_CODEX_ENABLED": "false",
                "FS_TOOL_OPENAI_ENABLED": "true",
                "FS_TOOL_OPENAI_HOSTS": "api.openai.com",
            }
        )
        self.assertTrue(cfg.vlm_gpu.enabled)
        self.assertEqual(cfg.preferred_gpu_engine, "vlm_gpu")
        self.assertFalse(cfg.codex.enabled)
        # agent_grant stays false when selected agent tool is disabled.
        pol = cfg.build_cascade_policy(gpu_available=True)
        self.assertTrue(pol.gpu_available)
        self.assertFalse(pol.agent_grant)

        # Rejects -Thinking model variants fail-closed.
        with self.assertRaisesRegex(ValueError, "thinking_model_forbidden"):
            ToolsConfig.from_env({"FS_TOOL_VLM_GPU_MODEL": "Qwen/Qwen3-VL-8B-Thinking"})

        # Legacy DeepSeek engine switch still works explicitly when selected.
        ds_cfg = ToolsConfig.from_env(
            {
                "FS_CASCADE_SCHEME": "gpu-hybrid",
                "FS_GPU_ENGINE": "deepseek_ocr_2",
                "FS_TOOL_DEEPSEEK_OCR_ENABLED": "true",
            }
        )
        self.assertTrue(ds_cfg.deepseek_ocr_2.enabled)
        self.assertTrue(ds_cfg.build_cascade_policy(gpu_available=True).gpu_available)

        # Disabled engines return DISABLED immediately without calling worker/network.
        reg = cfg.build_registry(gpu_available=True)
        img = Image.new("RGB", (64, 32), "white")
        req = EngineRequest("a" * 64, 1, None, 300, None, img)
        self.assertEqual(reg.require("tesseract").run(req).status, "DISABLED")
        self.assertEqual(reg.require("paddle").run(req).status, "DISABLED")

        # AgentFacade respects disabled switch; HTTPS transport enforces max_retries=0.
        facade = cfg.build_agent_facade()
        self.assertFalse(facade.config.profiles["codex"].enabled)
        tp = cfg.build_transport_policy("openai_responses")
        self.assertTrue(tp.enabled)
        self.assertEqual(tp.max_retries, 0)
        self.assertTrue(tp.require_zdr)

    def test_rejects_invalid_bool_and_unknown_keys(self) -> None:
        with self.assertRaises(ValueError):
            parse_bool("maybe")
        with self.assertRaisesRegex(ValueError, "unknown_config_keys"):
            ToolsConfig.from_dict({"unknown_top": True})
        with self.assertRaisesRegex(ValueError, "unknown_tools"):
            ToolsConfig.from_dict({"tools": {"ghost": {"enabled": True}}})
        with self.assertRaisesRegex(ValueError, "unknown_gates"):
            ToolsConfig.from_dict({"gates": {"bypass": True}})
        with self.assertRaisesRegex(ValueError, "FS_TOOLS_CONFIG_must_be_absolute"):
            ToolsConfig.from_env({"FS_TOOLS_CONFIG": "relative/tools.json"})

    def test_loopback_serve_rejects_public_bind_and_handles_probe(self) -> None:
        serve = _load_serve()
        with self.assertRaisesRegex(ValueError, "non_loopback_bind_forbidden"):
            serve.make_server("0.0.0.0", 0, backend="probe")  # noqa: S104  # asserting public bind rejection

        with Scratch() as tmp:
            ok, reason = serve.verify_weights_dir(Path(tmp))
            self.assertFalse(ok)
            self.assertEqual(reason, "weights_sha256sums_missing")

        server = serve.make_server("127.0.0.1", 0, backend="probe", probe_echo=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}/v1/ocr"
            img = Image.new("RGB", (64, 32), "white")
            eng = DeepSeekGpuEngine(gpu_available=True, endpoint=endpoint, enabled=True)
            res = eng.run(EngineRequest("b" * 64, 1, (0, 0, 64, 32), 300, None, img))
            self.assertEqual(res.status, "OK")
            self.assertEqual(res.observations[0]["text"], "probe_ok")
            self.assertEqual(len(res.observations[0]["image_sha"]), 64)
        finally:
            server.shutdown()
            server.server_close()

    def test_vlm_gpu_loopback_serve_probe_and_rejections(self) -> None:
        vlm_serve = _load_vlm_gpu_serve()
        with self.assertRaisesRegex(ValueError, "non_loopback_bind_forbidden"):
            vlm_serve.make_server("0.0.0.0", 0, backend="probe")  # noqa: S104  # asserting public bind rejection
        with self.assertRaisesRegex(ValueError, "thinking_model_forbidden"):
            vlm_serve.make_server("127.0.0.1", 0, backend="probe", model_id="Qwen/Qwen3-VL-8B-Thinking")
        server = vlm_serve.make_server("127.0.0.1", 0, backend="probe", probe_echo=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}/v1/ocr"
            img = Image.new("RGB", (64, 32), "white")
            eng = VlmGpuEngine(gpu_available=True, endpoint=endpoint, enabled=True)
            res = eng.run(EngineRequest("c" * 64, 1, (0, 0, 64, 32), 400, None, img))
            self.assertEqual(res.status, "OK")
            self.assertEqual(res.observations[0]["temperature"], 0)
            self.assertEqual(res.observations[0]["seed"], 42)
            self.assertEqual(res.observations[0]["logprobs"], 5)
            self.assertTrue(res.observations[0]["guided_json"])
        finally:
            server.shutdown()
            server.server_close()

    def test_synthesis_config_and_hard_disabled_tools(self) -> None:
        from adapters.ocr.cascade.hybrid_runner import HybridCascadeExecutor
        from adapters.ocr.engines.synthesis_config import SynthesisConfig

        syn = SynthesisConfig.from_env(
            {
                "FS_BLOCK_CODEC": "zstd1",
                "FS_OCR_DPI": "400",
                "FS_OCR_MAX_PAGES": "120",
                "FS_DISABLED_TOOLS": "deepseek_ocr_2,codex",
                "FS_SYNTHESIS_BUDGET_USD8": "50000",
            }
        )
        self.assertEqual(syn.ocr_dpi, 400)
        self.assertEqual(syn.ocr_max_pages, 120)
        self.assertTrue(syn.is_disabled("deepseek_ocr_2"))
        self.assertEqual(syn.budget_usd8, 50_000)

        with self.assertRaisesRegex(ValueError, "tool_hard_disabled:deepseek_ocr_2"):
            ToolsConfig.from_env(
                {
                    "FS_CASCADE_SCHEME": "gpu-hybrid",
                    "FS_GPU_ENGINE": "deepseek_ocr_2",
                    "FS_TOOL_DEEPSEEK_OCR_ENABLED": "true",
                    "FS_DISABLED_TOOLS": "deepseek_ocr_2",
                }
            )

        cfg = ToolsConfig.from_file(ROOT / "deploy/tools.example.json")
        self.assertTrue(cfg.synthesis.is_disabled("deepseek_ocr_2"))
        executor, registry, policy = HybridCascadeExecutor.from_tools_config(cfg, gpu_available=True)
        self.assertFalse(policy.gpu_available)
        self.assertFalse(policy.agent_grant)
        self.assertEqual(executor.agents, {})
        self.assertEqual(registry.require("deepseek_ocr_2").spec.enabled, False)


if __name__ == "__main__":
    unittest.main()
