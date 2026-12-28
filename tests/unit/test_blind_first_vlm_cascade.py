"""8-threat Blind-First VLM cascade, VoI-MCKP, ADP-HT, RouteIdentityMonitor, and vlm-gpu suite."""

from __future__ import annotations

import hashlib
import json
import random
import unittest
from decimal import Decimal
from pathlib import Path

from PIL import Image, ImageDraw

from adapters.ocr.cascade.cascade import CascadePolicy, CascadeRouter, CascadeScheme
from adapters.ocr.cascade.evidence import (
    FORBIDDEN_KEYS,
    MASK_GRAY_HEX,
    SOM_ALPHABET,
    AnchorLeakError,
    EvidenceBundle,
    asymmetric_pad_box,
    crop_evidence_png,
    detect_border_ink_contact,
    is_packing_mode_allowed,
    som_tag,
)
from adapters.ocr.cascade.hybrid_runner import HybridCascadeExecutor
from adapters.ocr.cascade.packing import (
    CONTACT_SHEET_HEIGHT,
    CONTACT_SHEET_WIDTH,
    TWO_SCALE_CONTEXT_SIZE,
    TWO_SCALE_DETAIL_SIZE,
    ContactSheetItem,
    pack_contact_sheet_3x3,
    pack_two_scale_cpi,
)
from adapters.ocr.cascade.routing import (
    AdpHtPacer,
    DisputedRegion,
    criticality_weight,
    plan_voi_mckp,
    reconcile_blind_reading,
)
from adapters.ocr.engines.registry import EngineRequest, EngineResult
from adapters.ocr.engines.vlm_gpu import (
    VlmGpuConfig,
    VlmGpuEngine,
    detect_ngram_repetition,
    dynamic_max_tokens,
    is_forbidden_thinking_model,
)
from adapters.providers.billing import (
    BillingDiscrepancyError,
    PriceCard,
    USD8Wallet,
    estimate_preflight_reserve_usd8,
)
from adapters.providers.identity_monitor import (
    CanaryBudgetGuard,
    RouteIdentityMonitor,
    VisualKbfGenerator,
    estimate_image_tokens,
    validate_som_bijection,
    validate_token_footprint,
)
from adapters.providers.protocol import (
    CHANNELS,
    VLM_SLOT_FIELD_ORDER,
    Packet,
    core_parse_decimal,
    observation_first_batch_schema,
    validate_observation_first_response,
    validate_observation_first_slot,
)
from adapters.providers.transports.cli_live import AgyDirectAdapter, DirectCliConfig

ROOT = Path(__file__).resolve().parents[2]


def _make_digit_img(text: str, size: tuple[int, int] = (200, 80)) -> Image.Image:
    img = Image.new("RGB", size, "#FFFFFF")
    draw = ImageDraw.Draw(img)
    draw.text((24, 28), text, fill="#111827")
    return img


class BlindFirstThreatMatrixTests(unittest.TestCase):
    def test_threat1_zero_anchor_leak_and_non_numeric_som(self) -> None:
        # 100 crops with mutated OCR candidates must yield byte-identical wire packets.
        img = _make_digit_img("123,45")
        png, size, _ = crop_evidence_png(img, (10, 10, 180, 70), dpi=400)
        for i in range(100):
            addr = {"page": 1, "row": i + 1, "col": 3}
            b1 = EvidenceBundle.create(
                address=addr,
                png_bytes=png,
                image_size=size,
                dpi=400,
                candidates=(f"{i}999", "wrong"),
                neighbors={"left": "100", "right": "200"},
                conflict_card={"kind": "ocr_disagreement", "candidates": ["a", "b"]},
            )
            b2 = EvidenceBundle.create(
                address=addr,
                png_bytes=png,
                image_size=size,
                dpi=400,
                candidates=(f"{i}000", "other"),
                neighbors={"left": "999", "right": "888"},
                conflict_card={"kind": "arithmetic_mismatch", "expected_sum": "777"},
            )
            p1 = b1.to_provider_packet("AA", response_mode="observation_first")
            p2 = b2.to_provider_packet("AA", response_mode="observation_first")
            self.assertEqual(p1.instruction(), p2.instruction())
            wire = json.loads(p1.text)
            for key in FORBIDDEN_KEYS:
                self.assertNotIn(key, wire)

        # Direct injection of forbidden keys fails closed with AnchorLeakError.
        with self.assertRaises(AnchorLeakError):
            Packet(("AA",), ("ocr_candidates",), "{}").instruction()
        with self.assertRaises(AnchorLeakError):
            Packet(("AA",), (), json.dumps({"expected_sum": "100"})).instruction()

        # Non-numeric SoM alphabet has zero digits and zero homoglyphs.
        self.assertEqual(len(SOM_ALPHABET), 20)
        for ch in "0123456789BILOSZ":
            self.assertNotIn(ch, SOM_ALPHABET)
        tags = [som_tag(i) for i in range(400)]
        self.assertEqual(len(set(tags)), 400)
        self.assertTrue(all(not any(c.isdigit() for c in t) for t in tags))

        # Packing modes guard: row/strip/full_page forbidden for numeric verification.
        self.assertFalse(is_packing_mode_allowed("row"))
        self.assertFalse(is_packing_mode_allowed("strip"))
        self.assertFalse(is_packing_mode_allowed("full_page"))
        self.assertTrue(is_packing_mode_allowed("full_page", local_gpu_tsr_fallback=True))
        self.assertTrue(is_packing_mode_allowed("contact_sheet_3x3_som"))
        self.assertTrue(is_packing_mode_allowed("two_scale_same_turn_cpi"))

        # AGY CLI prompt contains no OCR hints.
        agy = AgyDirectAdapter(DirectCliConfig(agy_enabled=True, model="m"))
        argv, _ = agy._build_command(
            "agy",
            task_path=Path("/x/task.json"),
            schema_path=Path("/x/schema.json"),
            image_path=Path("/x/evidence.png"),
            out_path=Path("/x/out.json"),
            work_dir=Path("/x"),
        )
        prompt = argv[argv.index("-p") + 1]
        self.assertNotIn("OCR hints", prompt)
        self.assertIn("visible pixels only", prompt)

        # Contact-Sheet 3x3 exact geometry and slot cap (<= 9).
        items = [
            ContactSheetItem(address={"page": 1, "row": i}, image=_make_digit_img(f"{i},00"), ocr_candidates=("999",))
            for i in range(9)
        ]
        cs_bundle, escalated = pack_contact_sheet_3x3(items, dpi=400)
        self.assertIsNotNone(cs_bundle)
        assert cs_bundle is not None
        self.assertEqual(escalated, [])
        self.assertEqual(cs_bundle.image_size, (CONTACT_SHEET_WIDTH, CONTACT_SHEET_HEIGHT))
        self.assertEqual(cs_bundle.packing_mode, "contact_sheet_3x3_som")
        self.assertEqual(len(cs_bundle.slot_map or {}), 9)
        with self.assertRaises(ValueError):
            pack_contact_sheet_3x3(items + items[:1], dpi=400)

        # SDF <= 1.0% gate: mutating ocr_candidates across 100 contact sheets causes 0% wire shift.
        sdf_shifts = 0
        for i in range(100):
            base_items = [
                ContactSheetItem(
                    address={"page": 1, "row": j}, image=_make_digit_img("25,00"), ocr_candidates=("25,00",)
                )
                for j in range(5)
            ]
            mut_items = [
                ContactSheetItem(
                    address={"page": 1, "row": j}, image=_make_digit_img("25,00"), ocr_candidates=(f"{i}{j}99",)
                )
                for j in range(5)
            ]
            b_a, _ = pack_contact_sheet_3x3(base_items, dpi=400)
            b_b, _ = pack_contact_sheet_3x3(mut_items, dpi=400)
            assert b_a is not None and b_b is not None
            if (
                b_a.png_sha != b_b.png_sha
                or b_a.to_provider_packet("AA").instruction() != b_b.to_provider_packet("AA").instruction()
            ):
                sdf_shifts += 1
        self.assertLessEqual(sdf_shifts / 100.0, 0.01)

    def test_threat2_two_scale_gray_mask_and_source_arithmetic_mismatch(self) -> None:
        page = Image.new("RGB", (1200, 400), "#FFFFFF")
        draw = ImageDraw.Draw(page)
        target_box = (400, 150, 560, 210)
        other_box_1 = (100, 150, 260, 210)
        other_box_2 = (700, 150, 860, 210)
        draw.text((120, 170), "3", fill="#111827")
        draw.text((420, 170), "25", fill="#111827")
        draw.text((720, 170), "24", fill="#111827")

        bundle = pack_two_scale_cpi(
            page,
            target_box,
            numeric_boxes=(other_box_1, other_box_2, target_box),
            context_box=(0, 60, 1200, 340),
            address={"page": 1, "row": 4, "col": 5},
            dpi=400,
        )
        self.assertEqual(bundle.packing_mode, "two_scale_same_turn_cpi")
        self.assertEqual(bundle.image_size, TWO_SCALE_CONTEXT_SIZE)
        self.assertEqual(len(bundle.extra_pngs), 1)
        self.assertEqual(bundle.media_resolutions, ("low", "high"))

        # Verify physically masked gray #E5E7EB appears in context strip (and not target text bleed).
        import io

        ctx_img = Image.open(io.BytesIO(bundle.png_bytes)).convert("RGB")
        det_img = Image.open(io.BytesIO(bundle.extra_pngs[0])).convert("RGB")
        self.assertEqual(det_img.size, TWO_SCALE_DETAIL_SIZE)
        expected_rgb = (229, 231, 235)
        self.assertIn(expected_rgb, set(ctx_img.getdata()))
        self.assertEqual(MASK_GRAY_HEX, "#E5E7EB")

        # 50 synthetic tables with intentional author error (3 * 8 = 25): 0% override on sharp!
        overrides = 0
        for i in range(50):
            slot = {
                "slot_id": "AA",
                "visual_quality": "sharp",
                "cell_state": "value_present",
                "raw_lexeme": "25",
                "uncertainty_reason": "none",
                "decimal_check_str": "25",
            }
            eq_addrs = (
                {"page": 1, "row": i, "col": 1},
                {"page": 1, "row": i, "col": 2},
                {"page": 1, "row": i, "col": 3},
            )
            out = reconcile_blind_reading(
                slot,
                l1_candidates=("25",),
                address={"page": 1, "row": i, "col": 3},
                arithmetic_status="mismatch",
                equation_addresses=eq_addrs,
            )
            self.assertEqual(out.action, "accept_verbatim")
            self.assertTrue(out.source_arithmetic_mismatch)
            self.assertEqual(out.value_decimal, Decimal("25"))
            self.assertEqual(len(out.equation_addresses), 3)
            if out.value_decimal != Decimal("25"):
                overrides += 1
        self.assertEqual(overrides, 0)

        # Degraded crop + arithmetic mismatch must NOT silently accept verbatim.
        degraded = {
            "slot_id": "AA",
            "visual_quality": "degraded_readable",
            "cell_state": "value_present",
            "raw_lexeme": "25",
            "uncertainty_reason": "blur_low_dpi",
            "decimal_check_str": "25",
        }
        out_deg = reconcile_blind_reading(
            degraded,
            l1_candidates=("25",),
            address={"page": 1, "row": 1},
            arithmetic_status="mismatch",
        )
        self.assertEqual(out_deg.action, "gap")
        self.assertTrue(out_deg.needs_arbitration)

    def test_threat3_and_4_asymmetric_padding_and_minus_sign_preservation(self) -> None:
        # Δ_L = min(0.8*h_g, 0.35*d_left), Δ_R = min(0.6*h_g, 0.35*d_right), Δ_T=Δ_B=min(0.25*h_g, 0.30*d_row)
        left, t, r, b = asymmetric_pad_box(
            (100, 100, 200, 140),
            (1000, 1000),
            glyph_height_px=30.0,
            d_left_px=100.0,
            d_right_px=100.0,
            d_row_px=100.0,
        )
        self.assertEqual((100 - left, r - 200, 100 - t, b - 140), (24, 18, 8, 8))

        # Tight neighbor spacing caps padding and clamps 2 px past grid lines.
        l2, t2, r2, b2 = asymmetric_pad_box(
            (100, 100, 200, 140),
            (1000, 1000),
            glyph_height_px=40.0,
            d_left_px=20.0,
            d_right_px=20.0,
            d_row_px=10.0,
            grid_lines={"left": 96, "right": 204, "top": 99, "bottom": 141},
        )
        self.assertGreaterEqual(l2, 94)
        self.assertLessEqual(r2, 206)
        self.assertGreaterEqual(t2, 97)
        self.assertLessEqual(b2, 143)

        # Clean negative signs, accounting parentheses, and dashes (0.0% sign loss).
        for raw, expected in [
            ("−1 234,50", Decimal("-1234.50")),
            ("-1\u00a0234,50", Decimal("-1234.50")),
            ("(1 234,50)", Decimal("-1234.50")),
            ("0,00", Decimal("0.00")),
        ]:
            self.assertEqual(core_parse_decimal(raw), expected, raw)
        for dash in ("—", "–", "-"):
            slot = {
                "slot_id": "AA",
                "visual_quality": "sharp",
                "cell_state": "dash_or_absent",
                "raw_lexeme": dash,
                "uncertainty_reason": "none",
                "decimal_check_str": None,
            }
            res = validate_observation_first_slot(slot)
            self.assertEqual(res["state_4"], "absent")
            self.assertIsNone(res["decimal"])

    def test_threat5_and_6_schema_decimal_and_blank_guards(self) -> None:
        sch_path = ROOT / "schemas/ocr/v1/vlm-slot.json"
        sch = json.loads(sch_path.read_text(encoding="utf-8"))
        self.assertEqual(tuple(sch["required"]), VLM_SLOT_FIELD_ORDER)
        self.assertEqual(tuple(sch["properties"].keys()), VLM_SLOT_FIELD_ORDER)
        self.assertFalse(sch["additionalProperties"])
        self.assertNotIn('"number"', json.dumps(sch))

        # Ambiguous separators fail closed (None), never silent 10^k shift.
        self.assertIsNone(core_parse_decimal("1.234"))
        self.assertIsNone(core_parse_decimal("1,234"))

        # Self-inconsistency raw_lexeme vs decimal_check_str -> gap (self_inconsistent_vlm), 0 retries.
        bad = {
            "slot_id": "AA",
            "visual_quality": "sharp",
            "cell_state": "value_present",
            "raw_lexeme": "12 345,67",
            "uncertainty_reason": "none",
            "decimal_check_str": "1234.56",
        }
        res_bad = validate_observation_first_slot(bad)
        self.assertEqual(res_bad["status"], "gap")
        self.assertEqual(res_bad["gap_reason"], "self_inconsistent_vlm")

        # Blank/unreadable contradictions rejected.
        blank_bad = {
            "slot_id": "AA",
            "visual_quality": "sharp",
            "cell_state": "empty_blank",
            "raw_lexeme": "123",
            "uncertainty_reason": "none",
            "decimal_check_str": None,
        }
        self.assertEqual(validate_observation_first_slot(blank_bad)["gap_reason"], "self_inconsistent_vlm")

        blank_ok = {
            "slot_id": "AA",
            "visual_quality": "sharp",
            "cell_state": "empty_blank",
            "raw_lexeme": None,
            "uncertainty_reason": "none",
            "decimal_check_str": None,
        }
        self.assertEqual(validate_observation_first_slot(blank_ok)["state_4"], "empty")

        # Bijection check rejects missing/duplicate/extra SoM tags.
        with self.assertRaisesRegex(ValueError, "som_bijection_mismatch"):
            validate_observation_first_response({"slots": [blank_ok]}, ["AA", "AC"])

        # Multi-image + media_resolution wire encoding in protocol channels.
        pkt = Packet(
            ("AA",),
            (),
            '{"bundle_id":"x"}',
            png=b"\x89PNG1",
            images=(b"\x89PNG2",),
            media_resolutions=("low", "high"),
            response_mode="observation_first",
        )
        gem = CHANNELS["gemini"].prepare("gemini-3", pkt)
        resolutions = [p["media_resolution"] for p in gem["contents"][0]["parts"] if "media_resolution" in p]
        self.assertEqual(resolutions, ["low", "high"])
        self.assertEqual(gem["generationConfig"]["responseSchema"], observation_first_batch_schema(("AA",)))
        oai = CHANNELS["responses"].prepare("gpt-5-mini", pkt)
        self.assertFalse(oai["store"])
        self.assertEqual(oai["max_output_tokens"], 80)

    def test_threat7_border_ink_contact_forces_two_scale(self) -> None:
        clipped = Image.new("RGB", (120, 60), "#FFFFFF")
        draw = ImageDraw.Draw(clipped)
        draw.line((1, 10, 1, 50), fill="#000000", width=2)  # ink in left 3 px band
        self.assertTrue(detect_border_ink_contact(clipped))
        clean = _make_digit_img("12,34")
        self.assertFalse(detect_border_ink_contact(clean))

        cs, escalated = pack_contact_sheet_3x3(
            [
                ContactSheetItem({"page": 1, "row": 1}, clipped),
                ContactSheetItem({"page": 1, "row": 2}, clean),
            ]
        )
        self.assertEqual(len(escalated), 1)
        self.assertIsNotNone(cs)
        assert cs is not None
        self.assertEqual(len(cs.slot_map or {}), 1)

        clipped_slot = {
            "slot_id": "AA",
            "visual_quality": "clipped_edge",
            "cell_state": "value_present",
            "raw_lexeme": "2450",
            "uncertainty_reason": "cut_border",
            "decimal_check_str": "2450",
        }
        self.assertEqual(validate_observation_first_slot(clipped_slot)["gap_reason"], "clipped_edge")

    def test_threat8_route_identity_monitor_cusum_and_e_process(self) -> None:
        # Level 1 patch calculator & ±8% tolerance.
        self.assertEqual(estimate_image_tokens(1104, 576, family="qwen3"), 35 * 18)
        self.assertEqual(estimate_image_tokens(1120, 280, family="gemini", media_resolution="low"), 280)
        self.assertEqual(estimate_image_tokens(320, 200, family="gemini", media_resolution="high"), 1120)
        self.assertTrue(validate_som_bijection(["AA", "AC"], ["AC", "AA"])[0])
        self.assertFalse(validate_som_bijection(["AA", "AC"], ["AA", "AA"])[0])
        self.assertTrue(validate_token_footprint(108, 100)[0])
        self.assertFalse(validate_token_footprint(109, 100)[0])

        # Exact e-process sequence from spec: [0, 1, 0, 0, 1, 0, 0, 0, 1] -> E_9 = 295.93 >= 100.0
        mon = RouteIdentityMonitor("ext_a", expected_model="model-v1")
        seq = [False, True, False, False, True, False, False, False, True]
        for bad in seq[:-1]:
            self.assertFalse(mon.observe_canary(bad))
        self.assertTrue(mon.observe_canary(seq[-1]))
        self.assertAlmostEqual(mon.e_val, 295.93, places=1)
        self.assertEqual(mon.gate_epoch, 1)
        directive = mon.quarantine_directive()
        self.assertEqual(directive["policy_action"], "pol_quarantine_route")
        self.assertFalse(directive["hidden_failover_allowed"])

        # Token ratio +10% trips CUSUM in 2 calls (sigma=0.02, k=0.5, h=5.0).
        mon_tok = RouteIdentityMonitor("ext_b")
        self.assertFalse(mon_tok.observe_token_ratio(110, 100, sigma=0.02))
        self.assertTrue(mon_tok.observe_token_ratio(110, 100, sigma=0.02))

        # Reported model drop or change triggers immediate quarantine.
        mon_drop = RouteIdentityMonitor("ext_c", expected_model="claude-x")
        self.assertTrue(mon_drop.observe_reported_model(None))
        self.assertEqual(mon_drop.quarantine_reason, "reported_model_disappeared")

        # 100% substitution detected within <= 1 batch (<= 120 probes).
        mon_sub = RouteIdentityMonitor("ext_d")
        rng = random.Random(7)  # noqa: S311  # deterministic test seed, non-crypto
        for _p in range(1, 121):
            if mon_sub.observe_canary(rng.random() < 0.90):
                break
        self.assertTrue(mon_sub.quarantined)
        self.assertLessEqual(mon_sub.canary_count, 120)

        # 20% dilution detected within <= 5 batches (<= 5 * 40 = 200 probes).
        mon_dil = RouteIdentityMonitor("ext_e")
        for _ in range(200):
            if mon_dil.observe_canary(rng.random() < 0.20):
                break
        self.assertTrue(mon_dil.quarantined)
        self.assertLessEqual(mon_dil.canary_count, 200)

        # Visual-KBF probe generator & 1.5% canary budget guard.
        probes = VisualKbfGenerator(seed=42, dpi=400).build_batch(4)
        self.assertEqual([p.kind for p in probes], ["sharp_number", "negative_number", "blank", "noise"])
        cbg = CanaryBudgetGuard(10_000_000, max_bps=150)
        self.assertEqual(cbg.cap_usd8, 150_000)
        self.assertTrue(cbg.allow_spend(100_000))
        self.assertFalse(cbg.allow_spend(60_000))


class RoutingWalletAndVlmGpuTests(unittest.TestCase):
    def test_voi_mckp_reference_scenario_and_wallet_split(self) -> None:
        regions = [
            DisputedRegion(
                "p1-r2-c1",
                {"page": 1, "row": 2, "col": 1},
                1,
                Decimal("0.30"),
                Decimal("0.02"),
                Decimal("0.10"),
                False,
                ocr_candidates=("104", "109"),
            ),
            DisputedRegion(
                "p12-r9-c5",
                {"page": 12, "row": 9, "col": 5},
                12,
                Decimal("0.40"),
                Decimal("0.25"),
                Decimal("0.50"),
                False,
                ocr_candidates=("12 450,00", "12450"),
            ),
            DisputedRegion(
                "p98-r4-c12",
                {"page": 98, "row": 4, "col": 12},
                98,
                Decimal("0.55"),
                Decimal("0.95"),
                Decimal("0.95"),
                True,
                ocr_candidates=("48 912 340,50", "48 912 340,5"),
            ),
        ]
        self.assertGreater(criticality_weight(regions[2]), criticality_weight(regions[0]))
        # 250_000 total -> 200_000 primary (80%) + 50_000 arbitration (20%)
        wallet = USD8Wallet(250_000, primary_ratio_bps=8000)
        self.assertEqual(wallet.primary_limit_usd8, 200_000)
        self.assertEqual(wallet.arbitration_limit_usd8, 50_000)
        plan = plan_voi_mckp(regions, wallet)
        self.assertEqual(
            plan.decisions,
            {"p1-r2-c1": "gap_human", "p12-r9-c5": "contact_sheet_cheap", "p98-r4-c12": "two_scale_strong"},
        )
        self.assertEqual(plan.reserved_primary_usd8, 191_000)
        for b in plan.bundles:
            for k in FORBIDDEN_KEYS:
                self.assertNotIn(k, b)

        # Strict int/no-float/no-bool billing checks + cache_read_per_1m_usd8.
        with self.assertRaises(TypeError):
            wallet.reserve("x", 10.5)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            wallet.reserve("y", True)  # type: ignore[arg-type]
        wallet.freeze("mckp:1:p12-r9-c5:contact_sheet_cheap", reason="timeout")
        with self.assertRaises(BillingDiscrepancyError):
            wallet.settle("mckp:1:p12-r9-c5:contact_sheet_cheap", 99_999)
        pc = PriceCard(
            input_per_1m_usd8=200_000_000, output_per_1m_usd8=1_000_000_000, cache_read_per_1m_usd8=10_000_000
        )
        cold = estimate_preflight_reserve_usd8(
            pc, visual_tokens=100, user_tokens=100, system_tokens=500, slot_count=1, cache_warm=False
        )
        warm = estimate_preflight_reserve_usd8(
            pc, visual_tokens=100, user_tokens=100, system_tokens=500, slot_count=1, cache_warm=True
        )
        assert cold is not None and warm is not None
        self.assertLess(warm, cold)

    def test_adp_ht_streaming_and_executor_quarantine_gate(self) -> None:
        wallet = USD8Wallet(100_000)
        pacer = AdpHtPacer(wallet, expected_regions=50)
        for i in range(50):
            r = DisputedRegion(
                f"s-{i}", {"page": i + 1, "row": 1}, i + 1, Decimal("0.5"), Decimal("0.5"), Decimal("0.5")
            )
            pacer.route_one(r)
        self.assertLessEqual(wallet.committed_usd8("primary"), wallet.primary_limit_usd8)

        # Quarantined route prevents any call in HybridCascadeExecutor.
        calls = {"n": 0}

        class _SpyAgent:
            def run_bundle(self, bundle, *, targets=("value",)):
                calls["n"] += 1
                return EngineResult("agy", "m", "OK", observations=({"answer": {"value": "1"}},))

        mon = RouteIdentityMonitor("agy", expected_model="m1")
        mon.observe_reported_model("wrong-model")
        self.assertTrue(mon.quarantined)
        ex = HybridCascadeExecutor(agents={"agy": _SpyAgent()}, identity_monitor=mon)
        recs = [
            {"kind": "region", "status": "OK", "gaps": []},
            {"kind": "word", "profile": "ocr", "text": "10", "confidence": "40.0"},
            {
                "kind": "cell",
                "box": [5, 5, 80, 40],
                "rows": [0, 1],
                "columns": [0, 1],
                "readings": {"ocr": {"words": [2], "text": "10"}},
            },
        ]
        rep = ex.execute_page(
            recs,
            page_image=_make_digit_img("10"),
            policy=CascadePolicy(scheme=CascadeScheme.CPU_HYBRID_AGENT, agent_grant=True),
        )
        self.assertEqual(calls["n"], 0)
        self.assertEqual(rep.decisions[0].reason, "route_quarantined")

    def test_vlm_gpu_manifest_integrity_and_guards(self) -> None:
        vlm_dir = ROOT / "engines/vlm-gpu"
        sums = (vlm_dir / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
        self.assertTrue(sums)
        for line in sums:
            expected, rel = line.split("  ", 1)
            actual = hashlib.sha256((vlm_dir / rel).read_bytes()).hexdigest()
            self.assertEqual(actual, expected, rel)

        manifest = json.loads((vlm_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertFalse(manifest["enabled_by_default"])
        self.assertEqual(manifest["network_mode"], "none")
        self.assertEqual(manifest["max_retries"], 0)
        self.assertFalse(manifest["paid_fallback_allowed"])
        self.assertIn("DeepSeek-OCR-2", manifest["rejected_models"])

        self.assertTrue(is_forbidden_thinking_model("Qwen/Qwen3-VL-8B-Thinking"))
        self.assertFalse(is_forbidden_thinking_model("Qwen/Qwen3-VL-8B-Instruct"))
        with self.assertRaisesRegex(ValueError, "thinking_model_forbidden"):
            VlmGpuConfig(model="Qwen/Qwen3-VL-4B-Thinking")
        self.assertEqual(dynamic_max_tokens(3), 210)
        self.assertTrue(detect_ngram_repetition("a b c d " * 5, n=4, max_repeats=3))
        self.assertFalse(detect_ngram_repetition("12 34 56 78 90 11 22", n=4, max_repeats=3))

        eng = VlmGpuEngine(
            gpu_available=True,
            enabled=True,
            runner=lambda _r: {"status": "OK", "observations": [{"text": "foo bar baz qux " * 5}], "confidence": 0.9},
        )
        res = eng.run(EngineRequest("a" * 64, 1, None, 400, None, _make_digit_img("1")))
        self.assertEqual(res.status, "ENGINE_UNAVAILABLE")
        self.assertIn("vlm_repetition_loop", res.gaps)

        # 100-page / 500-cell / $0.10 budget scenario: late-page totals prioritized over early headers.
        big_regions: list[DisputedRegion] = []
        for idx in range(50):
            big_regions.append(
                DisputedRegion(
                    f"h-{idx}",
                    {"page": 1 + (idx % 5), "row": idx},
                    1 + (idx % 5),
                    Decimal("0.35"),
                    Decimal("0.02"),
                    Decimal("0.10"),
                    False,
                )
            )
        for idx in range(400):
            big_regions.append(
                DisputedRegion(
                    f"b-{idx}",
                    {"page": 6 + (idx % 85), "row": idx},
                    6 + (idx % 85),
                    Decimal("0.35"),
                    Decimal("0.20"),
                    Decimal("0.35"),
                    False,
                )
            )
        for idx in range(50):
            big_regions.append(
                DisputedRegion(
                    f"t-{idx}",
                    {"page": 91 + (idx % 10), "row": idx},
                    91 + (idx % 10),
                    Decimal("0.45"),
                    Decimal("0.90"),
                    Decimal("0.90"),
                    True,
                )
            )
        big_wallet = USD8Wallet(10_000_000, primary_ratio_bps=8000)
        big_plan = plan_voi_mckp(big_regions, big_wallet)
        headers_escalated = sum(
            1 for i in range(50) if big_plan.decisions[f"h-{i}"] in ("contact_sheet_cheap", "two_scale_strong")
        )
        body_escalated = sum(1 for i in range(400) if big_plan.decisions[f"b-{i}"] == "contact_sheet_cheap")
        totals_strong = sum(1 for i in range(50) if big_plan.decisions[f"t-{i}"] == "two_scale_strong")
        # Exact LP-MCKP allocation uses 100% of the 80% primary pool:
        # 400 body (contact_sheet) + 15 late-page totals (two_scale_strong) + 10 headers from 130_000 remainder.
        self.assertEqual(body_escalated, 400)
        self.assertEqual(totals_strong, 15)
        self.assertEqual(headers_escalated, 10)
        self.assertEqual(big_wallet.committed_usd8("primary"), big_wallet.primary_limit_usd8)

        # CascadeRouter.route_document enforces CPU-only zero spend.
        doc_rep = CascadeRouter().route_document(
            [DisputedRegion("d1", {"page": 1, "row": 1}, 1, Decimal("0.5"), Decimal("0.9"), Decimal("0.9"))],
            policy=CascadePolicy(scheme=CascadeScheme.CPU_ONLY, budget_usd8=500_000),
        )
        self.assertEqual(doc_rep.decisions["d1"], "gap_human")
        self.assertEqual(doc_rep.wallet_summary["committed_primary_usd8"], 0)


if __name__ == "__main__":
    unittest.main()
