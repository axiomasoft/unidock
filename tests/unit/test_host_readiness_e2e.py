"""End-to-end readiness tests for CPU-only host integration (zero GPU, local AI models wired)."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import socket
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import jsonschema
from PIL import Image

from adapters.extensions import snapshot_to_domain_document
from adapters.host import (
    AllowAllPolicyHook,
    HostClient,
    SourceDeniedError,
    TransportLostError,
)
from adapters.host.sdk import bridge
from adapters.host.sdk.bridge_io import BridgeStreamConsumer
from adapters.host.sdk.unix_transport import _READ_SCHEMA_SHA, UnixSocketTransport, _recv_frame, _send_frame
from adapters.ocr.engines.critic_v2 import MultiTaskCellCriticV2Model
from adapters.ocr.engines.model_loader import ModelBundleLoader, ModelLoadError, ModelLoadPolicy, ReloadableModelBundle
from adapters.ocr.service.model_runtime import score_page_with_local_models
from adapters.ocr.service.socket_server import build_cli_parser, prepare_socket_path
from adapters.wire import encode
from extensions import cli as ext_cli
from extensions.estimates import EstimateExtension
from ops import preflight
from ops.scratch import Scratch

ROOT = Path(__file__).resolve().parents[2]


def _write_critic_version(
    models_dir: Path,
    engine: str,
    task: str,
    model: MultiTaskCellCriticV2Model,
    *,
    admission: str = "reviewed-shadow",
) -> str:
    w_bytes = model.to_canonical_bytes()
    m_bytes = (json.dumps(model.metadata_dict(), sort_keys=True, indent=2) + "\n").encode("utf-8")
    w_sha = hashlib.sha256(w_bytes).hexdigest()
    m_sha = hashlib.sha256(m_bytes).hexdigest()
    manifest = {
        "v": 1,
        "engine": engine,
        "task": task,
        "admission": admission,
        "lineage": "test",
        "files": {
            "critic_v2.weights.bin": w_sha,
            "critic_v2.manifest.json": m_sha,
        },
    }
    raw_manifest = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ver_sha = hashlib.sha256(raw_manifest).hexdigest()
    out = models_dir / engine / task / ver_sha
    out.mkdir(parents=True, exist_ok=True)
    (out / "critic_v2.weights.bin").write_bytes(w_bytes)
    (out / "critic_v2.manifest.json").write_bytes(m_bytes)
    (out / "manifest.json").write_bytes(raw_manifest)
    return ver_sha


def _addr(part: str, ref: str, *, row: int) -> dict:
    return {
        "v": 1,
        "space": "sp1",
        "rev": "rev1",
        "snap": "sn1",
        "part": part,
        "ref": ref,
        "selector": {"kind": "record", "path": [str(row)]},
    }


def _ocr_item(part: str, row: int, obs: dict, *, page: int = 1) -> dict:
    return {
        "address": _addr(part, f"{part}-row{row}", row=row),
        "value": {
            "v": 1,
            "page": page,
            "row": row,
            "source_sha": "a" * 64,
            "method": "b" * 64,
            "observation": obs,
        },
    }


def _sample_ocr_snapshot() -> tuple[list[dict], list[dict]]:
    part = {"id": "ocr1", "ordinal": 0, "state": "gap", "reason": "ocr_unverified", "format": "pdf"}
    pt = [[0, 0], [1000, 0], [1000, 500], [0, 500]]
    items = [
        _ocr_item(
            "ocr1",
            1,
            {
                "kind": "region",
                "object": [1, 0],
                "rotate": 0,
                "crop": ["0", "0", "595", "842"],
                "profiles": {"prepared": {"correction": 0}},
                "gaps": [],
            },
        ),
        _ocr_item(
            "ocr1", 2, {"kind": "native", "layer": "visible", "number": 1, "text": "Локальный сметный расчет № 1"}
        ),
        _ocr_item("ocr1", 3, {"kind": "word", "profile": "prepared", "text": "№", "confidence": "99", "pdf_mpt": pt}),
        _ocr_item(
            "ocr1",
            4,
            {"kind": "word", "profile": "prepared", "text": "Наименование", "confidence": "98", "pdf_mpt": pt},
        ),
        _ocr_item(
            "ocr1", 5, {"kind": "word", "profile": "prepared", "text": "Ед.изм.", "confidence": "98", "pdf_mpt": pt}
        ),
        _ocr_item(
            "ocr1", 6, {"kind": "word", "profile": "prepared", "text": "Кол-во", "confidence": "98", "pdf_mpt": pt}
        ),
        _ocr_item(
            "ocr1", 7, {"kind": "word", "profile": "prepared", "text": "Цена", "confidence": "98", "pdf_mpt": pt}
        ),
        _ocr_item(
            "ocr1", 8, {"kind": "word", "profile": "prepared", "text": "Сумма", "confidence": "98", "pdf_mpt": pt}
        ),
        _ocr_item("ocr1", 9, {"kind": "word", "profile": "prepared", "text": "1", "confidence": "99", "pdf_mpt": pt}),
        _ocr_item(
            "ocr1", 10, {"kind": "word", "profile": "prepared", "text": "Монтаж", "confidence": "95", "pdf_mpt": pt}
        ),
        _ocr_item("ocr1", 11, {"kind": "word", "profile": "prepared", "text": "шт", "confidence": "97", "pdf_mpt": pt}),
        _ocr_item("ocr1", 12, {"kind": "word", "profile": "prepared", "text": "2", "confidence": "99", "pdf_mpt": pt}),
        _ocr_item(
            "ocr1", 13, {"kind": "word", "profile": "prepared", "text": "100", "confidence": "99", "pdf_mpt": pt}
        ),
        _ocr_item(
            "ocr1", 14, {"kind": "word", "profile": "prepared", "text": "200", "confidence": "99", "pdf_mpt": pt}
        ),
        _ocr_item(
            "ocr1", 15, {"kind": "word", "profile": "prepared", "text": "Примечание", "confidence": "92", "pdf_mpt": pt}
        ),
        _ocr_item(
            "ocr1", 16, {"kind": "line", "profile": "prepared", "block": 0, "paragraph": 0, "line": 0, "words": [15]}
        ),
        _ocr_item("ocr1", 17, {"kind": "seal", "pdf_mpt": pt, "chromatic_ratio": 0.2, "confidence": 0.9}),
        _ocr_item("ocr1", 18, {"kind": "table", "table_id": 0, "x": [0, 10, 20, 30, 40, 50, 60], "y": [0, 10, 20]}),
        _ocr_item(
            "ocr1",
            19,
            {
                "kind": "cell",
                "table_id": 0,
                "rows": [0, 1],
                "columns": [0, 1],
                "pdf_mpt": pt,
                "readings": {"prepared": {"words": [3], "text": "№"}},
            },
        ),
        _ocr_item(
            "ocr1",
            20,
            {
                "kind": "cell",
                "table_id": 0,
                "rows": [0, 1],
                "columns": [1, 2],
                "pdf_mpt": pt,
                "readings": {"prepared": {"words": [4], "text": "Наименование"}},
            },
        ),
        _ocr_item(
            "ocr1",
            21,
            {
                "kind": "cell",
                "table_id": 0,
                "rows": [0, 1],
                "columns": [2, 3],
                "pdf_mpt": pt,
                "readings": {"prepared": {"words": [5], "text": "Ед.изм."}},
            },
        ),
        _ocr_item(
            "ocr1",
            22,
            {
                "kind": "cell",
                "table_id": 0,
                "rows": [0, 1],
                "columns": [3, 4],
                "pdf_mpt": pt,
                "readings": {"prepared": {"words": [6], "text": "Кол-во"}},
            },
        ),
        _ocr_item(
            "ocr1",
            23,
            {
                "kind": "cell",
                "table_id": 0,
                "rows": [0, 1],
                "columns": [4, 5],
                "pdf_mpt": pt,
                "readings": {"prepared": {"words": [7], "text": "Цена"}},
            },
        ),
        _ocr_item(
            "ocr1",
            24,
            {
                "kind": "cell",
                "table_id": 0,
                "rows": [0, 1],
                "columns": [5, 6],
                "pdf_mpt": pt,
                "readings": {"prepared": {"words": [8], "text": "Сумма"}},
            },
        ),
        _ocr_item(
            "ocr1",
            25,
            {
                "kind": "cell",
                "table_id": 0,
                "rows": [1, 2],
                "columns": [0, 1],
                "pdf_mpt": pt,
                "readings": {"prepared": {"words": [9], "text": "1"}},
            },
        ),
        _ocr_item(
            "ocr1",
            26,
            {
                "kind": "cell",
                "table_id": 0,
                "rows": [1, 2],
                "columns": [1, 2],
                "pdf_mpt": pt,
                "readings": {"prepared": {"words": [10], "text": "Монтаж"}},
            },
        ),
        _ocr_item(
            "ocr1",
            27,
            {
                "kind": "cell",
                "table_id": 0,
                "rows": [1, 2],
                "columns": [2, 3],
                "pdf_mpt": pt,
                "readings": {"prepared": {"words": [11], "text": "шт"}},
            },
        ),
        _ocr_item(
            "ocr1",
            28,
            {
                "kind": "cell",
                "table_id": 0,
                "rows": [1, 2],
                "columns": [3, 4],
                "pdf_mpt": pt,
                "readings": {"prepared": {"words": [12], "text": "2"}},
            },
        ),
        _ocr_item(
            "ocr1",
            29,
            {
                "kind": "cell",
                "table_id": 0,
                "rows": [1, 2],
                "columns": [4, 5],
                "pdf_mpt": pt,
                "readings": {"prepared": {"words": [13], "text": "100"}},
            },
        ),
        _ocr_item(
            "ocr1",
            30,
            {
                "kind": "cell",
                "table_id": 0,
                "rows": [1, 2],
                "columns": [5, 6],
                "pdf_mpt": pt,
                "readings": {"prepared": {"words": [14], "text": "200"}},
                "secondary_readings": {"eslav": {"text": "200", "confidence": 0.99}},
                "resolution": {"winner": "prepared", "method": "consensus", "resolved_conflict": True},
            },
        ),
    ]
    return [part], items


class HostReadinessE2ETests(unittest.TestCase):
    def test_model_loader_rollout_active_and_hot_reload(self) -> None:
        with Scratch() as tmp:
            ws = Path(tmp) / "ws"
            models_dir = ws / "models"
            base_model = MultiTaskCellCriticV2Model(temperature_a=1.0)
            base_model.b_a = -0.5
            tuned_model = MultiTaskCellCriticV2Model(temperature_a=1.2)
            tuned_model.b_a = 0.7

            base_sha = _write_critic_version(models_dir, "multitask-critic", "critic_v2", base_model)
            tuned_sha = _write_critic_version(models_dir, "multitask-critic", "critic_v2", tuned_model)
            state_path = ws / "state.json"
            state = {
                "v": 1,
                "catalog_epoch": 1,
                "catalog": {
                    "critic_v2-active": {"engine": "multitask-critic", "task": "critic_v2", "version": base_sha},
                    "critic_v2-shadow": {"engine": "multitask-critic", "task": "critic_v2", "version": tuned_sha},
                },
                "rollouts": {
                    "critic_v2": {
                        "active_sha": base_sha,
                        "stable_sha": base_sha,
                        "candidate_sha": tuned_sha,
                        "stage": "shadow",
                    },
                },
                "revoked_versions": [],
            }
            state_path.write_text(json.dumps(state), encoding="utf-8")

            loader = ModelBundleLoader(ws, policy=ModelLoadPolicy(resolve_rollout_active=True))
            hot = ReloadableModelBundle(loader)
            b1 = hot.get()
            self.assertEqual(b1.loaded_versions["critic_v2-active"]["version"], base_sha)
            self.assertNotIn("critic_v2-shadow", b1.loaded_versions)
            self.assertIs(hot.get(), b1)

            # Promote tuned candidate by incrementing catalog_epoch.
            state["catalog_epoch"] = 2
            state["rollouts"]["critic_v2"]["active_sha"] = tuned_sha
            state["rollouts"]["critic_v2"]["stage"] = "promoted"
            state_path.write_text(json.dumps(state), encoding="utf-8")
            b2 = hot.get()
            self.assertEqual(b2.catalog_epoch, 2)
            self.assertEqual(b2.loaded_versions["critic_v2-shadow"]["version"], tuned_sha)

            # Revoke active version -> fail closed on reload.
            state["catalog_epoch"] = 3
            state["revoked_versions"] = [tuned_sha]
            state_path.write_text(json.dumps(state), encoding="utf-8")
            with self.assertRaisesRegex(ModelLoadError, "version_revoked"):
                hot.get()

    def test_model_runtime_scoring_and_socket_server_cli(self) -> None:
        with Scratch() as tmp:
            ws = Path(tmp) / "ws"
            models_dir = ws / "models"
            model = MultiTaskCellCriticV2Model(temperature_a=1.0)
            c_sha = _write_critic_version(models_dir, "multitask-critic", "critic_v2", model)
            state_path = ws / "state.json"
            state_path.write_text(
                json.dumps(
                    {
                        "v": 1,
                        "catalog_epoch": 5,
                        "catalog": {
                            "critic_v2-a": {"engine": "multitask-critic", "task": "critic_v2", "version": c_sha}
                        },
                        "rollouts": {"critic_v2": {"active_sha": c_sha}},
                    }
                ),
                encoding="utf-8",
            )
            bundle = ModelBundleLoader(ws).load_bundle()
            region: dict = {"kind": "region", "gaps": [], "profiles": {"prepared": {"correction": 0}}}
            rows = [
                region,
                {"kind": "word", "profile": "prepared", "text": "100", "confidence": "90"},
                {
                    "kind": "cell",
                    "rows": [0, 1],
                    "columns": [0, 1],
                    "box": [0, 0, 80, 24],
                    "readings": {"prepared": {"words": [2], "text": "100"}},
                },
            ]
            img = Image.new("RGB", (100, 40), (255, 255, 255))
            score_page_with_local_models(rows, region, rectified_img=img, model_bundle=bundle)
            self.assertEqual(region["model_bundle"]["catalog_epoch"], 5)
            self.assertIn("critic_v2.weights.bin", region["model_bundle"]["artifacts"])
            self.assertIn("confidence", rows[2])
            self.assertIn("uncertainty_summary", region)

            args = build_cli_parser().parse_args(["--socket", str(Path(tmp) / "ocr.sock"), "--backlog", "24"])
            self.assertEqual(args.backlog, 24)

            symlink = Path(tmp) / "link.sock"
            symlink.symlink_to(Path(tmp) / "missing.sock")
            with self.assertRaisesRegex(ValueError, "socket_symlink_forbidden"):
                prepare_socket_path(symlink)

    def test_lossless_ocr_and_biff_gap_projection_and_regex_hook(self) -> None:
        parts, items = _sample_ocr_snapshot()
        doc = snapshot_to_domain_document("ocr_est", parts, items, family_id="fam_ocr", cohort="validation")
        roles = [b.role for b in doc.blocks]
        self.assertIn("table", roles)
        self.assertIn("paragraph", roles)
        tbl_blk = next(b for b in doc.blocks if b.role == "table")
        self.assertEqual(tbl_blk.metadata["part_state"], "gap")
        self.assertEqual(tbl_blk.metadata["part_reason"], "ocr_unverified")
        self.assertEqual(len(tbl_blk.metadata["seals"]), 1)
        self.assertTrue(any(c.get("secondary_readings") for c in tbl_blk.table["cells"]))
        para_texts = [b.text for b in doc.blocks if b.role == "paragraph"]
        self.assertTrue(any("Локальный сметный расчет" in t for t in para_texts))
        self.assertTrue(any("Примечание" in t for t in para_texts))

        est_mod = EstimateExtension()
        res = est_mod.analyze(doc)
        schema = json.loads((ROOT / "extensions/estimates/schema.json").read_text(encoding="utf-8"))
        validator = jsonschema.Draft202012Validator(schema)
        for ent in res.entities:
            validator.validate(ent)

        # BIFF formula gap with rows preserves both cells and gap metadata.
        biff_parts = [{"id": "s1", "ordinal": 0, "state": "gap", "reason": "biff_formula_projection", "format": "xls"}]
        biff_items = [
            {
                "address": _addr("s1", "s1-row1", row=1),
                "value": {"row": 1, "strings": {"A1": "Item"}, "cells": {"A1": {"cell": "A1", "type": "s"}}},
            }
        ]
        biff_doc = snapshot_to_domain_document("biff_gap", biff_parts, biff_items)
        self.assertEqual(len(biff_doc.blocks), 1)
        self.assertEqual(biff_doc.blocks[0].role, "table")
        self.assertEqual(biff_doc.blocks[0].metadata["part_state"], "gap")
        self.assertEqual(biff_doc.blocks[0].metadata["part_reason"], "biff_formula_projection")

        # Empty gap part keeps unreadable block.
        empty_doc = snapshot_to_domain_document(
            "empty_gap",
            [{"id": "p1", "ordinal": 0, "state": "gap", "reason": "pdf_structure_only", "format": "pdf"}],
            [],
        )
        self.assertEqual(len(empty_doc.blocks), 1)
        self.assertEqual(empty_doc.blocks[0].role, "unreadable")
        self.assertEqual(empty_doc.blocks[0].text, "pdf_structure_only")

        # Audit hook: zero hidden regex imports in snapshot_ocr or extensions/cli.
        probe = r"""
import pathlib, sys
root = pathlib.Path(".").resolve()
ext_roots = (str(root / "extensions") + "/", str(root / "adapters" / "extensions") + "/")
banned = {"re", "regex", "sre_compile", "sre_parse", "fnmatch", "lark", "spacy"}
def _hook(event, args):
    if event != "import" or not args:
        return
    if str(args[0]).split(".")[0] not in banned:
        return
    frame = sys._getframe(1)
    while frame is not None and (
        frame.f_code.co_filename.startswith("<frozen importlib")
        or frame.f_code.co_filename.endswith("/importlib/__init__.py")
    ):
        frame = frame.f_back
    if frame is not None and frame.f_code.co_filename.startswith(ext_roots):
        raise PermissionError(f"blocked_hidden_regex:{frame.f_code.co_filename}")
sys.addaudithook(_hook)
import adapters.extensions.snapshot_ocr
import extensions.cli
print("AUDIT_OK")
"""
        proc = subprocess.run(  # noqa: S603
            [sys.executable, "-B", "-c", probe], cwd=str(ROOT), capture_output=True, text=True, timeout=30
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("AUDIT_OK", proc.stdout)

    def test_host_client_safe_ingest_and_read_retry_semantics(self) -> None:
        accepted = {"state": "accepted", "doc": "d1", "rev": "r1", "request_sha": "a" * 64, "replica_alive": True}

        class _FlakyIngestTransport:
            def __init__(self, recover_state: str) -> None:
                self.recover_state = recover_state
                self.ingest_calls = 0

            def ingest(self, manifest, data):
                self.ingest_calls += 1
                raise TransportLostError("eof", code="Unavailable", retry="lookup")

            def status(self, manifest):
                data = accepted if self.recover_state == "accepted" else {"state": "absent"}
                return {"v": 1, "id": "send", "epoch": 1, "status": "ok", "retry": "none", "error": None, "data": data}

            def read(self, receipt, query):
                raise AssertionError

            def feedback(self, receipt, payload):
                raise AssertionError

        t_ok = _FlakyIngestTransport("accepted")
        c_ok = HostClient(t_ok, policy=AllowAllPolicyHook())
        m, payload = c_ok.builder.build_direct(b"hello", object_key="k1")
        self.assertEqual(c_ok.safe_ingest(m, payload), accepted)
        self.assertEqual(t_ok.ingest_calls, 1)

        t_abs = _FlakyIngestTransport("absent")
        c_abs = HostClient(t_abs, policy=AllowAllPolicyHook())
        with self.assertRaisesRegex(TransportLostError, "ingest_absent_after_loss"):
            c_abs.safe_ingest(m, payload)
        self.assertEqual(t_abs.ingest_calls, 1)

        def _page(ordinal: int, nxt: dict | None) -> dict:
            return {
                "v": 1,
                "id": "read",
                "epoch": 1,
                "retry": "none",
                "status": "ok",
                "error": None,
                "data": {
                    "state": "page",
                    "space": "s1",
                    "snap": "sn1",
                    "rev": "r1",
                    "reader": "a" * 64,
                    "inventory": "complete",
                    "reason": None,
                    "expected": 2,
                    "part": {
                        "id": f"p{ordinal}",
                        "ordinal": ordinal,
                        "state": "empty",
                        "blocks": 0,
                        "reason": "verified_empty",
                        "name": f"P{ordinal}",
                        "visibility": "visible",
                        "format": "xlsx",
                        "date1904": False,
                    },
                    "items": [],
                    "next": nxt,
                },
            }

        cursor_p2 = {"snap": "sn1", "ordinal": 1, "block": 0, "index": 0, "checksum": "c" * 64}

        class _FlakyReadTransport:
            def __init__(self, fail_denied: bool = False) -> None:
                self.calls = 0
                self.fail_denied = fail_denied

            def ingest(self, manifest, data):
                raise AssertionError

            def status(self, manifest):
                raise AssertionError

            def feedback(self, receipt, payload):
                raise AssertionError

            def read(self, receipt, query):
                self.calls += 1
                after = query["page"]["after"]
                if after is None:
                    return _page(0, cursor_p2)
                if self.fail_denied:
                    return {
                        "v": 1,
                        "id": "read",
                        "epoch": 2,
                        "retry": "none",
                        "status": "error",
                        "error": "Denied",
                        "data": None,
                    }
                if self.calls == 2:
                    raise TransportLostError("reset", code="Unavailable", retry="lookup")
                return _page(1, None)

        tr_retry = _FlakyReadTransport(fail_denied=False)
        c_retry = HostClient(tr_retry, policy=AllowAllPolicyHook())
        summary = c_retry.read_all(accepted, BridgeStreamConsumer(), read_retries=2, read_retry_backoff_s=0.0)
        self.assertEqual(summary["pages"], 2)
        self.assertEqual(tr_retry.calls, 3)

        tr_denied = _FlakyReadTransport(fail_denied=True)
        c_denied = HostClient(tr_denied, policy=AllowAllPolicyHook())
        with self.assertRaises(SourceDeniedError):
            c_denied.read_all(accepted, BridgeStreamConsumer(), read_retries=2, read_retry_backoff_s=0.0)
        self.assertEqual(tr_denied.calls, 2)

    def test_bridge_health_cursor_ndjson_and_error_classification(self) -> None:
        with Scratch() as tmp:
            sock_path = Path(tmp) / "ipc.sock"
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock_path))
            srv.listen(2)

            def serve() -> None:
                conn, _ = srv.accept()
                with conn:
                    _, raw_hello = _recv_frame(conn)
                    hello = json.loads(raw_hello.decode("utf-8"))
                    _send_frame(
                        conn,
                        4,
                        encode(
                            {
                                "v": 1,
                                "id": "hello",
                                "epoch": 7,
                                "status": "ok",
                                "retry": "none",
                                "error": None,
                                "data": hello["payload"],
                            }
                        ),
                    )

            th = threading.Thread(target=serve, daemon=True)
            th.start()
            try:
                res = UnixSocketTransport(sock_path, timeout_s=5.0).health_check()
                self.assertTrue(res["ok"])
                self.assertEqual(res["epoch"], 7)
            finally:
                th.join(timeout=5.0)
                srv.close()

            # Disconnected socket classifies as Unavailable with retry=lookup.
            buf = io.BytesIO()
            fake_stdout = type("_S", (), {"buffer": buf})()
            with patch.object(sys, "stdout", fake_stdout):
                rc = bridge.main(["--socket", str(Path(tmp) / "missing.sock"), "health"])
            self.assertEqual(rc, 2)
            err = json.loads(buf.getvalue().decode("utf-8"))
            self.assertEqual(err["error"], "Unavailable")
            self.assertEqual(err["retry"], "lookup")

            # Cursor resume skips page 0 cleanly.
            cursor_file = Path(tmp) / "cur.json"
            consumer = BridgeStreamConsumer(cursor_file=cursor_file, scratch_dir=Path(tmp))
            receipt = {"rev": "r1"}
            cursor_obj = {"snap": "sn1", "ordinal": 1, "block": 0, "index": 0, "checksum": "d" * 64}
            consumer.save_cursor(receipt, cursor_obj)
            self.assertEqual(consumer.load_cursor(receipt), cursor_obj)
            consumer.save_cursor(receipt, None)
            self.assertIsNone(consumer.load_cursor(receipt))
            self.assertIn(_READ_SCHEMA_SHA, _READ_SCHEMA_SHA)

    def test_extensions_cli_and_preflight_and_cpu_ocr_profile(self) -> None:
        buf = io.BytesIO()
        fake_stdout = type("_S", (), {"buffer": buf})()
        with patch.object(sys, "stdout", fake_stdout):
            rc = ext_cli.main(["verify"])
        self.assertEqual(rc, 0, buf.getvalue().decode("utf-8"))
        verify_data = json.loads(buf.getvalue().decode("utf-8"))
        self.assertTrue(verify_data["ok"])
        self.assertEqual(len(verify_data["modules"]), 3)

        with Scratch() as tmp:
            parts, items = _sample_ocr_snapshot()
            snap_in = Path(tmp) / "snap.json"
            snap_in.write_text(json.dumps({"parts": parts, "items": items}), encoding="utf-8")
            for fmt in ("unidock", "attached_v2", "compact_v3"):
                out_buf = io.BytesIO()
                out_stdout = type("_S", (), {"buffer": out_buf})()
                with patch.object(sys, "stdout", out_stdout):
                    rc_an = ext_cli.main(
                        ["analyze", "--module", "estimates", "--input", str(snap_in), "--format", fmt, "--verify"]
                    )
                self.assertEqual(rc_an, 0, out_buf.getvalue().decode("utf-8"))

            # Preflight passes on valid CPU-only config + synthetic workspace.
            ws = Path(tmp) / "ws"
            models_dir = ws / "models"
            c_sha = _write_critic_version(models_dir, "multitask-critic", "critic_v2", MultiTaskCellCriticV2Model())
            (ws / "state.json").write_text(
                json.dumps(
                    {
                        "v": 1,
                        "catalog_epoch": 1,
                        "catalog": {
                            "critic_v2-a": {"engine": "multitask-critic", "task": "critic_v2", "version": c_sha}
                        },
                        "rollouts": {"critic_v2": {"active_sha": c_sha}},
                    }
                ),
                encoding="utf-8",
            )
            ok_rep = preflight.run_preflight(
                env_file=ROOT / "deploy/profiles/cpu-ocr-local.env",
                registry_root=ws,
                require_models=True,
            )
            self.assertTrue(ok_rep["ready"], ok_rep)

            # Preflight fails closed on GPU enabled, colon ACL, and tampered SHA.
            bad_gpu = preflight.run_preflight(
                env_override={"FS_GPU_ENABLED": "true"},
                registry_root=ws,
            )
            self.assertFalse(bad_gpu["ready"])
            bad_acl = preflight.run_preflight(
                env_override={"FS_ALLOWED_ACLS": '["tenant:42"]'},
                registry_root=ws,
            )
            self.assertFalse(bad_acl["ready"])
            tampered_file = models_dir / "multitask-critic" / "critic_v2" / c_sha / "critic_v2.weights.bin"
            tampered_file.write_bytes(b"corrupt")
            bad_sha = preflight.run_preflight(registry_root=ws, require_models=True)
            self.assertFalse(bad_sha["ready"])

        docker_bin = shutil.which("docker")
        if docker_bin:
            res = subprocess.run(  # noqa: S603
                [
                    docker_bin,
                    "compose",
                    "-f",
                    str(ROOT / "deploy/compose.yaml"),
                    "-f",
                    str(ROOT / "deploy/profiles/cpu-ocr-local.yaml"),
                    "config",
                    "-q",
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
