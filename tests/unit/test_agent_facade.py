"""Unit tests for the unified config-driven AgentFacade, drivers, router, tasks, and media prep."""

from __future__ import annotations

import io
import json
import stat
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

from PIL import Image

from adapters.ocr.engines.tools_config import ToolsConfig
from adapters.providers import (
    AgentConfigBundle,
    AgentFacade,
    AgentProfile,
    CostTier,
    InputLimits,
    MediaArtifact,
    PrivacyTier,
    QuotaTracker,
    SelectionPolicy,
    StrictTemplateFormatter,
    TaskRouteSpec,
    default_task_registry,
    prepare_media,
)
from adapters.providers.protocol import AnchorLeakError
from adapters.providers.schemas import project_strict_openai_schema, strip_null_optionals
from ops.scratch import Scratch

ROOT = Path(__file__).resolve().parents[2]


def _make_png(size: tuple[int, int] = (64, 32), color: str = "white") -> bytes:
    im = Image.new("RGB", size, color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _make_fake_cli(root: Path, name: str, script: str) -> Path:
    path = root / name
    path.write_text("#!/usr/bin/env python3\n" + script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class _QuarantineMonitor:
    def __init__(self, routes: set[str]) -> None:
        self.quarantined_routes = routes
        self.recorded: list[tuple[str, dict]] = []

    def is_quarantined(self, route_key: str) -> bool:
        return route_key in self.quarantined_routes

    def record_observation(self, route_key: str, provenance: dict) -> None:
        self.recorded.append((route_key, dict(provenance)))


class AgentFacadeTests(unittest.TestCase):
    def test_tools_config_v2_example_and_env_overrides(self) -> None:
        cfg = ToolsConfig.from_file(ROOT / "deploy/tools.example.json")
        self.assertEqual(cfg.config_schema, "tools-config/2")
        self.assertIsNotNone(cfg.agent_bundle)
        assert cfg.agent_bundle is not None
        self.assertIn("agy-helium", cfg.agent_bundle.profiles)
        self.assertIn("agy-neon", cfg.agent_bundle.profiles)
        self.assertIn("codex-tera", cfg.agent_bundle.profiles)
        self.assertTrue(all(not p.enabled for p in cfg.agent_bundle.profiles.values()))
        self.assertEqual(len(cfg.agent_bundle.benchmark_matrix), 4)

        env_cfg = ToolsConfig.from_env(
            {
                "FS_TOOLS_CONFIG": str(ROOT / "deploy/tools.example.json"),
                "FS_AGENT_GRANT": "true",
                "FS_AGENT_PROFILE": "codex-tera",
                "FS_AGENT_PROFILE_CODEX_TERA_ENABLED": "true",
                "FS_AGENT_PROFILE_CODEX_TERA_MODEL": "gpt-6.2-tera",
                "FS_AGENT_PROFILE_CODEX_TERA_EFFORT": "high",
            }
        )
        assert env_cfg.agent_bundle is not None
        self.assertEqual(env_cfg.agent_bundle.preferred_agent, "codex-tera")
        prof = env_cfg.agent_bundle.get_profile("codex-tera")
        self.assertTrue(prof.enabled)
        self.assertEqual(prof.model, "gpt-6.2-tera")
        self.assertEqual(prof.effort, "high")

    def test_tools_config_v1_backward_compat(self) -> None:
        v1 = ToolsConfig.from_dict(
            {
                "schema": "tools-config/1",
                "agent_grant": True,
                "tools": {"agy": {"enabled": True, "model": "gemini-helium-low"}},
            }
        )
        assert v1.agent_bundle is not None
        prof = v1.agent_bundle.get_profile("agy")
        self.assertTrue(prof.enabled)
        self.assertEqual(prof.model_family, "gemini")
        self.assertEqual(prof.driver, "agy")

    def test_strict_template_formatter_and_blind_first_guards(self) -> None:
        with self.assertRaisesRegex(ValueError, "unsafe_template_field"):
            StrictTemplateFormatter.validate_template("{a.b}", frozenset({"a"}))
        with self.assertRaisesRegex(ValueError, "undeclared_template_variable"):
            StrictTemplateFormatter.validate_template("{secret}", frozenset({"doc_code"}))

        reg = default_task_registry()
        spec = reg.get("cell_transcribe")
        with self.assertRaises(AnchorLeakError):
            spec.render_prompt({}, address={"ocr_candidates": ["123"]})

        with self.assertRaisesRegex(ValueError, "cannot_weaken_blind_first"):
            reg.register(replace(spec, blind_first=False), replace_existing=True)

    def test_media_prep_fast_path_downscale_and_pdf_rasterizer(self) -> None:
        reg = default_task_registry()
        small_png = _make_png((64, 32))
        art_cell = MediaArtifact.from_image_bytes(small_png, size=(64, 32), address={"p": 1}, packing_mode="cell")
        prep_fast = prepare_media(art_cell, InputLimits(), task_spec=reg.get("cell_transcribe"))
        self.assertEqual(prep_fast.image_bytes_list[0], small_png)

        # Forbidden packing mode for Blind-First cell task.
        art_full = MediaArtifact.from_image_bytes(small_png, size=(64, 32), address={"p": 1}, packing_mode="full_page")
        with self.assertRaisesRegex(ValueError, "forbidden_packing_mode"):
            prepare_media(art_full, InputLimits(), task_spec=reg.get("cell_transcribe"))

        # Oversized image downscaled deterministically.
        big_png = _make_png((400, 300))
        art_big = MediaArtifact.from_image_bytes(big_png, size=(400, 300), address={"p": 1}, packing_mode="full_page")
        prep_scaled = prepare_media(
            art_big,
            InputLimits(max_image_pixels=20_000, max_image_bytes=200_000),
            task_spec=reg.get("visual_page_extract"),
        )
        sw, sh = prep_scaled.image_sizes[0]
        self.assertLessEqual(sw * sh, 20_500)

        # Injected rasterizer handles PdfPageInput without touching real PDFs.
        calls: list[int] = []

        def fake_rast(_path: Path, _page: int, dpi: int) -> Image.Image:
            calls.append(dpi)
            return Image.new("RGB", (100, 100), "white")

        pdf_art = MediaArtifact.from_pdf_page(Path("/nonexistent.pdf"), page_no=1, address={"p": 1})
        prep_pdf = prepare_media(
            pdf_art,
            InputLimits(max_dpi=200, max_image_pixels=100_000),
            task_spec=reg.get("visual_page_extract"),
            pdf_rasterizer=fake_rast,
        )
        self.assertEqual(len(prep_pdf.image_bytes_list), 1)
        self.assertEqual(calls[0], 72)

    def test_strict_openai_schema_projection_and_null_strip(self) -> None:
        canonical = json.loads((ROOT / "schemas/eval/v1/visual-page.json").read_text(encoding="utf-8"))
        strict = project_strict_openai_schema(canonical)
        self.assertEqual(set(strict["required"]), set(strict["properties"]))
        vis_prop = strict["properties"]["blocks"]["items"]["properties"]["visibility"]
        self.assertEqual(vis_prop["type"], ["string", "null"])
        self.assertIn(None, vis_prop["enum"])
        raw_resp = {
            "global_modifiers": None,
            "blocks": [
                {
                    "role": "title",
                    "bbox_norm": [0, 0, 1, 0.1],
                    "text": "Heading",
                    "visibility": None,
                    "criticality": "normal",
                    "value_state": None,
                    "table": None,
                }
            ],
        }
        cleaned = strip_null_optionals(raw_resp, canonical)
        self.assertNotIn("global_modifiers", cleaned)
        self.assertNotIn("table", cleaned["blocks"][0])

    def test_router_cross_family_quarantine_and_thread_safe_quota(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            fake_agy = _make_fake_cli(
                root,
                "agy_ok",
                'import json, sys\nassert "--effort" in sys.argv\nprint(json.dumps({"status":"SUCCESS","structured_output":{"value":"{\\"value\\": \\"42,50\\"}"}}))\n',
            )
            fake_codex = _make_fake_cli(
                root,
                "codex_ok",
                'import json, sys\nassert "--effort" in sys.argv\nout=sys.argv[sys.argv.index("-o")+1]\nopen(out,"w").write(json.dumps({"global_modifiers":None,"blocks":[{"role":"title","bbox_norm":[0,0,1,0.2],"text":"Hello","visibility":None,"criticality":"normal","value_state":None,"table":None}]}))\nprint(json.dumps({"type":"turn.completed"}))\n',
            )
            bundle = AgentConfigBundle(
                profiles={
                    "agy-helium": AgentProfile(
                        profile_id="agy-helium",
                        driver="agy",
                        kind="cli",
                        enabled=True,
                        model="gemini-helium-low",
                        model_family="gemini",
                        effort="low",
                        capabilities=("cell_transcribe",),
                        binary_path=str(fake_agy),
                        verify_model_identity=False,
                    ),
                    "agy-neon": AgentProfile(
                        profile_id="agy-neon",
                        driver="agy",
                        kind="cli",
                        enabled=True,
                        model="gemini-neon-high",
                        model_family="gemini",
                        effort="high",
                        capabilities=("visual_page_extract",),
                        binary_path=str(fake_agy),
                        verify_model_identity=False,
                    ),
                    "codex-tera": AgentProfile(
                        profile_id="codex-tera",
                        driver="codex",
                        kind="cli",
                        enabled=True,
                        model="gpt-6.1-tera",
                        model_family="openai",
                        effort="medium",
                        capabilities=("cell_transcribe", "visual_page_extract"),
                        binary_path=str(fake_codex),
                        verify_model_identity=False,
                    ),
                },
                task_routes={
                    "cell_transcribe": TaskRouteSpec(("agy-helium", "codex-tera")),
                    "visual_page_extract": TaskRouteSpec(("agy-neon", "codex-tera")),
                },
                benchmark_matrix=(),
                preferred_agent="agy-helium",
                agent_grant=True,
            )
            facade = AgentFacade(bundle)

            # AGY double-encoded scalar unwrapped cleanly internally.
            cell_art = MediaArtifact.from_image_bytes(_make_png(), size=(64, 32), address={"c": "A1"})
            resp_agy = facade.execute("cell_transcribe", cell_art)
            self.assertTrue(resp_agy.ok, resp_agy.gaps)
            self.assertEqual(resp_agy.data, {"value": "42,50"})
            assert resp_agy.provenance is not None
            self.assertEqual(resp_agy.provenance.profile_id, "agy-helium")
            self.assertEqual(resp_agy.provenance.effort, "low")

            # D15 cross-family exclusion skips BOTH agy-neon and agy-helium ("gemini") -> picks codex-tera.
            page_art = MediaArtifact.from_image_bytes(
                _make_png(), size=(64, 32), address={"p": 1}, packing_mode="full_page"
            )
            resp_cx = facade.execute(
                "visual_page_extract",
                page_art,
                variables={"doc_code": "DOC-1", "page_no": 1, "total_pages": 1},
                constraints=SelectionPolicy(exclude_model_families=frozenset({"gemini"})),
            )
            self.assertTrue(resp_cx.ok, resp_cx.gaps)
            assert resp_cx.provenance is not None
            self.assertEqual(resp_cx.provenance.profile_id, "codex-tera")
            self.assertEqual(resp_cx.provenance.model_family, "openai")
            self.assertEqual(resp_cx.data["blocks"][0]["text"], "Hello")

            # Quarantined primary route fails closed without silent failover.
            q_facade = AgentFacade(bundle, identity_monitor=_QuarantineMonitor({"agy-helium"}))
            q_dec = q_facade.select("cell_transcribe", cell_art)
            self.assertFalse(q_dec.ok)
            self.assertEqual(q_dec.failure_status, "ROUTE_QUARANTINED")

            # Thread-safe QuotaTracker reserves exact limit under concurrent threads.
            qt = QuotaTracker()
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(lambda _: qt.try_reserve("p", 3), range(16)))
            self.assertEqual(sum(results), 3)
            self.assertEqual(qt.used("p"), 3)

            # Privacy/cost constraint blocks expensive/less-private profile.
            priv_dec = facade.select(
                "cell_transcribe",
                cell_art,
                constraints=SelectionPolicy(
                    max_privacy_tier=PrivacyTier.LOCAL_OFFLINE, max_cost_tier=CostTier.FREE_LOCAL
                ),
            )
            self.assertFalse(priv_dec.ok)

    def test_codex_resilience_and_agy_codex_parity(self) -> None:
        from adapters.providers.protocol import som_tag
        from adapters.providers.schemas import project_observation_first_schema

        strict_obs = project_strict_openai_schema(project_observation_first_schema((som_tag(0),)))
        self.assertNotIn("$schema", strict_obs)
        self.assertNotIn("$schema", strict_obs["properties"]["slots"]["items"])
        self.assertNotIn("$id", strict_obs["properties"]["slots"]["items"])

        with Scratch() as tmp:
            root = Path(tmp)
            # Noisy stdout + warning item error + transient error + agent_message fallback (no -o file) + code fence.
            fake_codex_fallback = _make_fake_cli(
                root,
                "codex_fallback",
                r"""import json
print("diagnostic non-json banner")
print(json.dumps({"type":"item.completed","item":{"id":"i0","type":"error","message":"metadata warning"}}))
print(json.dumps({"type":"error","message":"Reconnecting..."}))
print(json.dumps({"type":"item.completed","item":{"id":"i1","type":"agent_message","text":"```json\n{\"value\": \"{\\\"value\\\": \\\"99,10\\\"}\"}\n```","model":"gpt-6.1-terra"}}))
print(json.dumps({"type":"turn.completed"}))
""",
            )
            fake_codex_failed = _make_fake_cli(
                root,
                "codex_failed",
                'import json\nprint(json.dumps({"type":"turn.failed","error":{"message":"model_rejected"}}))\n',
            )
            fake_codex_obs = _make_fake_cli(
                root,
                "codex_obs",
                'import json, sys\nout=sys.argv[sys.argv.index("-o")+1]\nopen(out,"w").write(json.dumps({"slots":[{"slot_id":"AA","visual_quality":"sharp","cell_state":"value_present","raw_lexeme":"99,10","uncertainty_reason":"none","decimal_check_str":"99.10"}]}))\nprint(json.dumps({"type":"turn.completed"}))\n',
            )
            fake_agy_obs = _make_fake_cli(
                root,
                "agy_obs",
                'import json\nprint(json.dumps({"status":"SUCCESS","structured_output":{"slots":[{"slot_id":"AA","visual_quality":"sharp","cell_state":"value_present","raw_lexeme":"99,10","uncertainty_reason":"none","decimal_check_str":"99.10"}]}}))\n',
            )
            bundle = AgentConfigBundle(
                profiles={
                    "codex-fb": AgentProfile(
                        profile_id="codex-fb",
                        driver="codex",
                        kind="cli",
                        enabled=True,
                        model="gpt-6.1-terra",
                        model_family="openai",
                        effort="low",
                        capabilities=("cell_transcribe",),
                        binary_path=str(fake_codex_fallback),
                        verify_model_identity=False,
                    ),
                    "codex-fail": AgentProfile(
                        profile_id="codex-fail",
                        driver="codex",
                        kind="cli",
                        enabled=True,
                        model="gpt-6.1-terra",
                        model_family="openai",
                        effort="low",
                        capabilities=("cell_transcribe",),
                        binary_path=str(fake_codex_failed),
                        verify_model_identity=False,
                    ),
                    "codex-obs": AgentProfile(
                        profile_id="codex-obs",
                        driver="codex",
                        kind="cli",
                        enabled=True,
                        model="gpt-6.1-terra",
                        model_family="openai",
                        effort="low",
                        capabilities=("observation_first",),
                        binary_path=str(fake_codex_obs),
                        verify_model_identity=False,
                    ),
                    "agy-obs": AgentProfile(
                        profile_id="agy-obs",
                        driver="agy",
                        kind="cli",
                        enabled=True,
                        model="gemini-helium-low",
                        model_family="gemini",
                        effort="low",
                        capabilities=("observation_first",),
                        binary_path=str(fake_agy_obs),
                        verify_model_identity=False,
                    ),
                },
                task_routes={
                    "cell_transcribe": TaskRouteSpec(("codex-fb", "codex-fail")),
                    "observation_first": TaskRouteSpec(("codex-obs", "agy-obs")),
                },
                benchmark_matrix=(),
                preferred_agent="codex-fb",
                agent_grant=True,
            )
            facade = AgentFacade(bundle)
            cell_art = MediaArtifact.from_image_bytes(_make_png(), size=(64, 32), address={"c": "B2"})
            r_fb = facade.execute(
                "cell_transcribe", cell_art, constraints=SelectionPolicy(preferred_profile="codex-fb")
            )
            self.assertTrue(r_fb.ok, r_fb.gaps)
            self.assertEqual(r_fb.data, {"value": "99,10"})
            assert r_fb.provenance is not None
            self.assertEqual(r_fb.provenance.reported_model, "gpt-6.1-terra")

            r_fail = facade.execute(
                "cell_transcribe", cell_art, constraints=SelectionPolicy(preferred_profile="codex-fail")
            )
            self.assertEqual(r_fail.status, "INVALID_OUTPUT")
            self.assertIn("codex_turn_failed:model_rejected", str((r_fail.raw_meta or {}).get("error_detail")))

            obs_art = MediaArtifact.from_image_bytes(
                _make_png(), size=(64, 32), address={"c": "B2"}, packing_mode="contact_sheet_3x3_som"
            )
            r_cx = facade.execute(
                "observation_first",
                obs_art,
                targets=(som_tag(0),),
                constraints=SelectionPolicy(preferred_profile="codex-obs"),
            )
            r_ag = facade.execute(
                "observation_first",
                obs_art,
                targets=(som_tag(0),),
                constraints=SelectionPolicy(preferred_profile="agy-obs"),
            )
            self.assertTrue(r_cx.ok, r_cx.gaps)
            self.assertTrue(r_ag.ok, r_ag.gaps)
            self.assertEqual(r_cx.data, r_ag.data)


if __name__ == "__main__":
    unittest.main()
