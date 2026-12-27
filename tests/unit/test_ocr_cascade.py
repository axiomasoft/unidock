"""Unit tests for 18.2 page states/vector drawings and 18.5 registry/confidence/evidence/cascade."""
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

from adapters.ocr.service import local
from adapters.ocr.service import page_prep as page
from adapters.ocr.cascade.cascade import CascadePolicy, CascadeRouter, CascadeScheme
from adapters.ocr.cascade.confidence import ConformalCalibrator, cell_confidence, region_confidence
from adapters.ocr.cascade.evidence import EvidenceBundle, crop_evidence_png
from adapters.ocr.engines.registry import (
    DeepSeekGpuEngine,
    EngineRegistry,
    EngineRequest,
    EngineResult,
    EngineSpec,
    EngineTier,
    VlmGpuEngine,
    default_registry,
)


def _blank_image(size=(120, 120)):
    return Image.new("RGB", size, "white")


def _drawing_image(size=(200, 200)):
    im = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(im)
    for y in range(20, 180, 20):
        draw.line((20, y, 180, y), fill="black", width=2)
    draw.rectangle((20, 20, 180, 180), outline="black", width=3)
    return im


def _sample_meta(*, visible="", hidden="", raster=(), operators=None, annotations=None):
    return {
        "page": 1,
        "geometry": {
            "object": [1, 0],
            "rotate": 0,
            "media": [0, 0, 200, 200],
            "crop": [0, 0, 200, 200],
            "unit": 1,
        },
        "native": {"visible": visible, "hidden": hidden, "glyphs": []},
        "raster": list(raster),
        "operators": operators if operators is not None else {},
        **({"annotations": annotations} if annotations is not None else {}),
    }


def _sample_records(status="OK"):
    return [
        {
            "kind": "region",
            "status": status,
            "object": [1, 0],
            "rotate": 0,
            "profiles": {"prepared": {"dpi": 300}},
            "gaps": [],
        },
        {
            "kind": "word",
            "profile": "prepared",
            "text": "100,50",
            "confidence": "96.0",
            "px": [[0, 0], [50, 0], [50, 20], [0, 20]],
            "pdf_mpt": [[0, 0], [50000, 0], [50000, 20000], [0, 20000]],
        },
        {
            "kind": "word",
            "profile": "prepared",
            "text": "20,0",
            "confidence": "88.0",
            "px": [[0, 0], [50, 0], [50, 20], [0, 20]],
            "pdf_mpt": [[0, 0], [50000, 0], [50000, 20000], [0, 20000]],
        },
        {
            "kind": "word",
            "profile": "ocr",
            "text": "20,00",
            "confidence": "82.0",
            "px": [[0, 0], [50, 0], [50, 20], [0, 20]],
            "pdf_mpt": [[0, 0], [50000, 0], [50000, 20000], [0, 20000]],
        },
        {
            "kind": "cell",
            "rows": [0, 1],
            "columns": [0, 1],
            "box": [20, 20, 120, 60],
            "pdf_mpt": [[0, 0], [50000, 0], [50000, 20000], [0, 20000]],
            "readings": {"prepared": {"words": [2], "text": "100,50"}},
            "alternatives": [["prepared"]],
            "conflict": False,
        },
        {
            "kind": "cell",
            "rows": [0, 1],
            "columns": [1, 2],
            "box": [20, 70, 120, 110],
            "pdf_mpt": [[0, 0], [50000, 0], [50000, 20000], [0, 20000]],
            "readings": {
                "prepared": {"words": [3], "text": "20,0"},
                "ocr": {"words": [4], "text": "20,00"},
            },
            "alternatives": [["prepared"], ["ocr"]],
            "conflict": True,
        },
    ]


class PageStatesAndVectorDrawingTests(unittest.TestCase):
    def test_vector_drawing_with_short_title_is_not_skipped(self):
        title = "Схема узла 1"
        thumb = _drawing_image()
        meta_ops = _sample_meta(visible=title, operators={"vector_ops": 12, "vector_only": True})
        self.assertTrue(page.is_vector_drawing(meta_ops, thumb))
        self.assertFalse(page.should_skip_ocr(meta_ops, thumb))

        meta_no_ops = _sample_meta(visible=title)
        self.assertTrue(page.is_vector_drawing(meta_no_ops, thumb))
        self.assertFalse(page.should_skip_ocr(meta_no_ops, thumb))

        meta_text_only = _sample_meta(visible="Обычный текстовый документ без графики", operators={"vector_ops": 0})
        self.assertTrue(page.should_skip_ocr(meta_text_only, _blank_image()))

    def test_distinguishes_empty_render_render_failed_and_ocr_empty(self):
        blank = _blank_image()
        drawing = _drawing_image()
        # EMPTY_RENDER
        res = page.read("dummy.pdf", 1, "ocr", preview=(_sample_meta(), blank))
        self.assertEqual(res["status"], page.STATUS_EMPTY_RENDER)
        # OCR_EMPTY on non-blank image
        with patch.object(page.worker, "tesseract", return_value=[]):
            res = page.read("dummy.pdf", 1, "ocr", preview=(_sample_meta(), drawing))
        self.assertEqual(res["status"], page.STATUS_OCR_EMPTY)
        # RENDER_FAILED raises RenderFailedError and local.observe records status=RENDER_FAILED
        with patch.object(page.worker, "render", side_effect=RuntimeError("pdftoppm boom")), \
                patch.object(page.worker, "inventory", return_value={"pages": 1, "poppler": 1, "gaps": []}):
            rows = local.observe("dummy.pdf", {"page": 1, "object": [1, 0], "rotate": 0, "images": []})
        self.assertEqual(rows[0]["status"], page.STATUS_RENDER_FAILED)
        self.assertIn("render_failed", rows[0]["gaps"])


class EngineRegistryTests(unittest.TestCase):
    def test_registry_and_gpu_unavailable(self):
        reg = default_registry(gpu_available=False)
        cpu_specs = reg.available(gpu_available=False)
        self.assertEqual([s.engine_id for s in cpu_specs], ["paddle", "tesseract"])
        gpu_specs = reg.available(EngineTier.GPU_VLM, gpu_available=True)
        self.assertEqual([s.engine_id for s in gpu_specs], ["paddleocr_vl", "vlm_gpu"])

        gpu = reg.require("vlm_gpu")
        res = gpu.run(EngineRequest("abc", 1, None, 300, None, _blank_image()))
        self.assertEqual(res.status, "GPU_UNAVAILABLE")
        self.assertIn("gpu_unavailable", res.gaps)

        with self.assertRaises(ValueError):
            reg.register(VlmGpuEngine())
        reg.register(
            VlmGpuEngine(
                gpu_available=True,
                runner=lambda req: EngineResult("vlm_gpu", "Qwen/Qwen3-VL-8B-Instruct", "OK", confidence=0.99),
            ),
            replace=True,
        )
        ok = reg.require("vlm_gpu").run(EngineRequest("abc", 1, None, 300, None, _blank_image()))
        self.assertEqual(ok.status, "OK")
        self.assertAlmostEqual(ok.confidence, 0.99)

        reg.register(DeepSeekGpuEngine())
        self.assertIsNotNone(reg.get("deepseek_ocr_2"))
        reg.unregister("vlm_gpu")
        with self.assertRaises(KeyError):
            reg.require("vlm_gpu")
        self.assertIsInstance(EngineRegistry().list_specs(), tuple)


class ConfidenceAndConformalTests(unittest.TestCase):
    def test_arithmetic_mismatch_zeros_confidence(self):
        cell = {"readings": {"prepared": {"text": "25"}}}
        cs = cell_confidence(cell, [99.0], arithmetic_status="mismatch")
        self.assertEqual(cs.score, 0.0)
        self.assertTrue(cs.conflict)
        self.assertTrue(cs.needs_review)
        self.assertIn("arithmetic_mismatch", cs.signals)

    def test_decimal_risk_and_critic_score(self):
        cell = {"readings": {"prepared": {"text": "123,"}}}
        cs = cell_confidence(cell, [95.0])
        self.assertLessEqual(cs.score, 0.35)
        self.assertIn("decimal_risk", cs.signals)

        clean = {"readings": {"prepared": {"text": "123,45"}}}
        cs_critic = cell_confidence(clean, [95.0], critic_score=0.4)
        self.assertEqual(cs_critic.score, 0.4)
        self.assertIn("critic_low_confidence", cs_critic.signals)

    def test_conformal_calibrator_and_fail_closed(self):
        small = ConformalCalibrator.fit([(0.99, 0.0)] * 5, alpha=0.02)
        self.assertEqual(small.threshold, 1.0)
        self.assertFalse(small.should_accept(0.99))

        samples = [(0.95, 0.0)] * 40 + [(0.90, 0.0)] * 30 + [(0.70, 1.0)] * 30
        cal = ConformalCalibrator.fit(samples, alpha=0.02)
        self.assertLess(cal.threshold, 1.0)
        self.assertGreaterEqual(cal.threshold, 0.70)
        self.assertFalse(cal.should_accept(cal.threshold))
        self.assertTrue(cal.should_accept(0.95))
        self.assertFalse(cal.should_accept(0.65))
        self.assertEqual(ConformalCalibrator.from_dict(cal.to_dict()), cal)

    def test_region_confidence_emits_conflict_cards(self):
        summary = region_confidence(_sample_records(), threshold=0.85)
        self.assertEqual(summary["status"], "OK")
        self.assertEqual(summary["conflict_count"], 1)
        self.assertEqual(len(summary["conflict_cards"]), 1)
        card = summary["conflict_cards"][0]
        self.assertEqual(card["kind"], "ocr_disagreement")
        self.assertEqual(card["candidates"], ["20,0", "20,00"])

        # arithmetic_by_cell exported and zeroes confidence on table product mismatch
        from adapters.ocr.cascade.confidence import arithmetic_by_cell
        recs = _sample_records() + [{"kind": "table", "products": [{"cells": [0], "status": "mismatch"}]}]
        arith = arithmetic_by_cell(recs)
        self.assertEqual(arith[0], "mismatch")
        summary2 = region_confidence(recs, threshold=0.85)
        self.assertEqual(summary2["min_cell_confidence"], 0.0)
        self.assertEqual(summary2["conflict_count"], 2)


class EvidenceAndCascadeTests(unittest.TestCase):
    def test_evidence_bundle_dpi_and_packet(self):
        img = _drawing_image()
        with self.assertRaises(ValueError):
            crop_evidence_png(img, (20, 20, 120, 60), dpi=200)
        png, size, sha = crop_evidence_png(img, (20, 20, 120, 60), dpi=300)
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertEqual(len(sha), 64)
        bundle = EvidenceBundle.create(
            address={"part": "ocr1", "page": 1},
            png_bytes=png,
            image_size=size,
            dpi=300,
            header="Цена",
            footnotes=("Примечание 1",),
            candidates=("20,0", "20,00"),
        )
        packet = bundle.to_provider_packet("cell-1")
        self.assertEqual(packet.png, png)
        self.assertIn("header", packet.context)
        self.assertIn("footnotes", packet.context)
        self.assertNotIn("ocr_candidates", packet.text)
        self.assertNotIn("20,00", packet.text)
        self.assertEqual(bundle.to_metadata_dict()["dpi"], 300)

    def test_cascade_schemes_and_gpu_unavailable_fallback(self):
        img = _drawing_image()
        recs = _sample_records()
        router = CascadeRouter()

        # cpu-only: high-conf cell accepted locally, disputed cell becomes explicit gap
        rep_cpu = router.route_page(
            recs,
            page_image=img,
            policy=CascadePolicy(scheme=CascadeScheme.CPU_ONLY, threshold=0.85),
            registry=default_registry(gpu_available=False),
            address_base={"page": 1, "source_sha": "a" * 64},
        )
        actions = {d.target_id: d.action for d in rep_cpu.decisions}
        self.assertEqual(actions, {"cell-0": "accept_local", "cell-1": "gap"})
        self.assertIsNotNone(rep_cpu.decisions[1].bundle)

        # cpu-hybrid-agent with grant -> escalate disputed cell to agy
        rep_agent = router.route_page(
            recs,
            page_image=img,
            policy=CascadePolicy(scheme=CascadeScheme.CPU_HYBRID_AGENT, agent_grant=True, preferred_agent="agy"),
            registry=default_registry(gpu_available=False),
            address_base={"page": 1, "source_sha": "a" * 64},
        )
        self.assertEqual(rep_agent.decisions[1].action, "escalate_agent")
        self.assertEqual(rep_agent.decisions[1].engine_used, "agy")

        # gpu-hybrid without GPU falls back cleanly to agent when granted
        rep_gpu_fallback = router.route_page(
            recs,
            page_image=img,
            policy=CascadePolicy(
                scheme=CascadeScheme.GPU_HYBRID,
                gpu_available=False,
                agent_grant=True,
            ),
            registry=default_registry(gpu_available=False),
            address_base={"page": 1, "source_sha": "a" * 64},
        )
        self.assertIn("gpu_unavailable", rep_gpu_fallback.gaps)
        self.assertEqual(rep_gpu_fallback.decisions[1].action, "escalate_agent")

        # gpu-hybrid with GPU available routes to vlm_gpu
        reg_gpu = default_registry(
            gpu_available=True,
            gpu_runner=lambda req: EngineResult("vlm_gpu", "Qwen/Qwen3-VL-8B-Instruct", "OK", confidence=0.97),
        )
        rep_gpu = router.route_page(
            recs,
            page_image=img,
            policy=CascadePolicy(scheme=CascadeScheme.GPU_HYBRID, gpu_available=True),
            registry=reg_gpu,
            address_base={"page": 1, "source_sha": "a" * 64},
        )
        self.assertEqual(rep_gpu.decisions[1].action, "escalate_gpu")
        self.assertEqual(rep_gpu.decisions[1].engine_used, "vlm_gpu")

        # Terminal states handled at level 0
        for status in ("EMPTY_RENDER", "RENDER_FAILED", "OCR_EMPTY"):
            term = router.route_page(
                [{"kind": "region", "status": status, "gaps": []}],
                policy=CascadePolicy(scheme=CascadeScheme.CPU_HYBRID_AGENT, agent_grant=True),
            )
            self.assertEqual(term.decisions[0].action, "gap")
            self.assertEqual(term.decisions[0].reason, status.lower())

    def test_router_fail_closed_threshold_one_and_nan(self):
        cal = ConformalCalibrator.fit([(0.99, 0.0)] * 5, alpha=0.02)
        self.assertEqual(cal.threshold, 1.0)
        recs = [
            {"kind": "word", "text": "100", "confidence": 100.0},
            {
                "kind": "cell",
                "box": [1, 1, 50, 20],
                "rows": [0, 1],
                "columns": [0, 1],
                "readings": {"best": {"text": "100", "words": [1]}},
                "cross_engine": True,
            },
        ]
        rep = CascadeRouter().route_page(recs, policy=CascadePolicy(calibrator=cal))
        self.assertEqual([d.action for d in rep.decisions], ["gap"])

        with self.assertRaises(ValueError):
            CascadePolicy(threshold=float("nan"))
        with self.assertRaises(ValueError):
            CascadePolicy(
                calibrator=ConformalCalibrator.from_dict(
                    {"threshold": "nan", "alpha": 0.02, "sample_count": 1}
                )
            )

    def test_vlm_and_critic_reject_nan_and_empty_ok(self):
        from adapters.ocr.engines.registry import MultiTaskCriticV2Engine, parse_vlm_response

        self.assertNotEqual(parse_vlm_response({})[0], "OK")
        self.assertEqual(parse_vlm_response({"status": "OK", "observations": []})[0], "OCR_EMPTY")
        self.assertEqual(
            parse_vlm_response({"status": "OK", "observations": [{"text": "1"}], "confidence": "nan"})[0],
            "ENGINE_UNAVAILABLE",
        )
        critic = MultiTaskCriticV2Engine(scorer=lambda _r: float("nan"))
        res = critic.run(EngineRequest("s", 1, None, 300, None, _blank_image()))
        self.assertEqual(res.status, "ENGINE_UNAVAILABLE")

    def test_gpu_unavailable_without_grant_emits_gap_and_zero_paid_calls(self) -> None:
        from adapters.ocr.cascade.hybrid_runner import HybridCascadeExecutor

        img = _drawing_image()
        recs = _sample_records()

        class _BoomAgent:
            def __init__(self) -> None:
                self.calls = 0

            def run_bundle(self, bundle, *, targets=("value",)):
                self.calls += 1
                raise AssertionError("hidden paid agent escalation must not happen without agent_grant")

        agent = _BoomAgent()
        executor = HybridCascadeExecutor(agents={"agy": agent})
        rep = executor.execute_page(
            recs,
            page_image=img,
            policy=CascadePolicy(
                scheme=CascadeScheme.GPU_HYBRID,
                gpu_available=False,
                agent_grant=False,
            ),
            registry=default_registry(gpu_available=False),
            address_base={"page": 1, "source_sha": "a" * 64},
        )
        self.assertEqual(agent.calls, 0)
        self.assertEqual(rep.escalations_sent, 0)
        self.assertIn("gpu_unavailable", rep.cascade.gaps)
        self.assertEqual(rep.decisions[0].action, "accept_local")
        self.assertEqual(rep.decisions[1].action, "gap")
        self.assertEqual(rep.decisions[1].reason, "gpu_unavailable")
        self.assertIsNotNone(rep.decisions[1].bundle)

        # Non-tabular low-confidence page under GPU_HYBRID + gpu_unavailable records gap cleanly.
        non_tab = [
            {"kind": "region", "status": "OK", "gaps": []},
            {"kind": "word", "profile": "ocr", "text": "12,3", "confidence": "40.0"},
        ]
        rep_nt = executor.execute_page(
            non_tab,
            page_image=img,
            policy=CascadePolicy(
                scheme=CascadeScheme.GPU_HYBRID,
                gpu_available=False,
                agent_grant=False,
            ),
            registry=default_registry(gpu_available=False),
            address_base={"page": 1, "source_sha": "b" * 64},
        )
        self.assertEqual(agent.calls, 0)
        self.assertIn("gpu_unavailable", rep_nt.cascade.gaps)
        self.assertEqual(rep_nt.decisions[0].action, "gap")
        self.assertEqual(rep_nt.decisions[0].reason, "gpu_unavailable")

    def test_degenerate_cell_box_skipped_safely_for_critic(self):
        img = _drawing_image()
        recs = [
            {"kind": "region", "status": "OK", "gaps": []},
            {
                "kind": "cell",
                "rows": [0, 1],
                "columns": [0, 1],
                "box": [50, 50, 10, 10],
                "readings": {"prepared": {"text": "10,00"}},
            },
            {
                "kind": "cell",
                "rows": [0, 1],
                "columns": [1, 2],
                "box": [20, 20, 80, 60],
                "readings": {"prepared": {"text": "20,00"}},
            },
        ]
        router = CascadeRouter()
        reg = default_registry(gpu_available=False)
        rep = router.route_page(
            recs,
            page_image=img,
            policy=CascadePolicy(scheme=CascadeScheme.CPU_ONLY),
            registry=reg,
            address_base={"page": 1, "source_sha": "c" * 64},
        )
        self.assertEqual(len(rep.decisions), 2)


if __name__ == "__main__":
    unittest.main()
