"""Unit tests for PG19 projector, SnapshotArchiveReviewStore, and 6-endpoint Review API server."""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import jsonschema

from adapters.host.review import (
    SnapshotArchiveReviewStore,
    create_review_server,
    db_rows_to_snapshot,
    snapshot_to_amendments,
)
from ops.scratch import Scratch
from tools.eval.snapshots import filter_approved_gold, save_snapshot, verify_sha256sums


def _sample_snap(doc_id: str = "DOC-1", status: str = "silver", source: bytes = b"original content") -> dict:
    return {
        "schema": "reference-snapshot/1",
        "snapshot_id": doc_id,
        "source_sha": hashlib.sha256(source).hexdigest(),
        "family_id": "fam_r",
        "cohort": "validation",
        "status": status,
        "provenance": {
            "generator": "agent-facade/agy-neon",
            "model": "gemini-neon-high",
            "reviewer": None,
            "human_verified": False,
            "discrepancies": [],
        },
        "pages": [
            {
                "page": 1,
                "width_mpt": 595000.0,
                "height_mpt": 842000.0,
                "rotation": 0,
                "blocks": [
                    {
                        "block_id": "p1:b1",
                        "role": "title",
                        "bbox": [10000.0, 10000.0, 200000.0, 30000.0],
                        "pdf_mpt": [10000.0, 10000.0, 200000.0, 30000.0],
                        "text": "Old Title",
                        "visibility": "visible",
                        "criticality": "normal",
                        "address_ref": "page:1:block:1",
                    },
                    {
                        "block_id": "p1:b2",
                        "role": "table",
                        "bbox": [10000.0, 40000.0, 300000.0, 120000.0],
                        "text": "tbl",
                        "visibility": "visible",
                        "criticality": "critical",
                        "table": {
                            "rows": 1,
                            "cols": 2,
                            "cells": [
                                {"row": 0, "col": 0, "text": "Item", "address_ref": "p1:r0c0"},
                                {"row": 0, "col": 1, "text": "100,00", "critical": True, "address_ref": "p1:r0c1"},
                            ],
                        },
                    },
                ],
            }
        ],
    }


class ReviewApiTests(unittest.TestCase):
    def test_status_request_contract_requires_personal_review_for_gold(self) -> None:
        path = Path(__file__).resolve().parents[2] / "schemas/host/v1/review-api.json"
        contract = json.loads(path.read_bytes())["$defs"]["status_request"]
        validator = jsonschema.Draft202012Validator(contract)
        request = {"status": "gold_verified", "reviewer": "expert"}
        self.assertFalse(validator.is_valid(request))
        for scope in ("batch", "unspecified", "bogus"):
            self.assertFalse(validator.is_valid(dict(request, review_scope=scope)))
        validator.validate(dict(request, review_scope="individual"))
        for status in ("silver", "disputed"):
            validator.validate(dict(request, status=status))

    def test_pg19_projector_and_amendment_diff(self) -> None:
        snap = db_rows_to_snapshot(
            meta={"snapshot_id": "PG-1", "source_sha": "b" * 64, "family_id": "fam_pg"},
            parts=[{"part": "sheet1", "width_mpt": 842000, "height_mpt": 595000, "rotation": 0}],
            blocks=[{"part": "sheet1", "block_id": "b1", "role": "paragraph", "text": "Hello", "bbox": [1, 2, 10, 20]}],
            findings=[{"part": "sheet1", "state": "gap", "reason": "unsupported_layer"}],
        )
        self.assertEqual(snap["status"], "silver")
        self.assertFalse(snap["provenance"]["human_verified"])
        self.assertEqual(len(snap["pages"][0]["blocks"]), 2)
        self.assertEqual(snap["pages"][0]["blocks"][1]["value_state"], "gap")

        after = json.loads(json.dumps(snap))
        after["pages"][0]["blocks"][0]["text"] = "Updated"
        diffs = snapshot_to_amendments(snap, after, reviewer="alice")
        self.assertEqual(len(diffs), 1)
        self.assertEqual(diffs[0]["before"], "Hello")
        self.assertEqual(diffs[0]["after"], "Updated")
        self.assertEqual(diffs[0]["reviewer"], "alice")

    def test_legacy_gold_remains_readable_without_admission_or_archive_changes(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            snaps = root / "snapshots"
            store = SnapshotArchiveReviewStore(snaps, root / "unpacked")
            legacy = _sample_snap("LEGACY", "gold_verified")
            legacy["provenance"].update(human_verified=True, reviewer="expert")
            path = save_snapshot(snaps, legacy, compressed=True, subdir="common", update_manifest=True)
            data = path.read_bytes()
            self.assertEqual(store.list_documents()["approved"], 0)
            self.assertEqual(store.list_documents(status="gold_verified")["documents"], [])
            for item in (store.list_documents()["documents"][0], store.list_training_summaries()[0]):
                self.assertEqual(item["status"], "silver")
                self.assertFalse(item["human_verified"])
            view = store.get_document("LEGACY")["snapshot"]
            self.assertEqual(view["status"], "silver")
            self.assertFalse(view["provenance"]["human_verified"])
            self.assertEqual(view["pages"], legacy["pages"])
            self.assertEqual(path.read_bytes(), data)

    def test_store_and_http_round_trip(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            snaps_dir = root / "snapshots"
            unpacked_dir = root / "unpacked"
            (unpacked_dir / "common").mkdir(parents=True)
            (unpacked_dir / "common/DOC-1.txt").write_bytes(b"original content")
            save_snapshot(snaps_dir, _sample_snap("DOC-1"), compressed=True, subdir="common", update_manifest=True)

            index_path = root / "index.json"
            index_path.write_text(json.dumps({"rows": [{"code": "DOC-1", "format": "txt"}]}), encoding="utf-8")

            store = SnapshotArchiveReviewStore(snaps_dir, unpacked_dir, index_path=index_path)
            with self.assertRaisesRegex(ValueError, "unsafe_doc_id"):
                store.get_document("../escape")

            # Machine silver snapshot must NOT pass filter_approved_gold.
            self.assertEqual(filter_approved_gold([_sample_snap("DOC-1", "silver")]), [])
            self.assertEqual(filter_approved_gold([_sample_snap("DOC-1", "gold_verified")]), [])

            srv = create_review_server(store, host="127.0.0.1", port=0)
            assert isinstance(srv, ThreadingHTTPServer)
            port = srv.server_port
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                base = f"http://127.0.0.1:{port}"
                # UI HTML
                with urllib.request.urlopen(f"{base}/", timeout=5) as r:  # noqa: S310  # loopback test URL
                    html = r.read().decode("utf-8")
                self.assertIn("unidock Review Studio", html)

                # List
                with urllib.request.urlopen(f"{base}/v1/review/documents", timeout=5) as r:  # noqa: S310
                    listing = json.loads(r.read().decode("utf-8"))
                self.assertEqual(listing["total"], 1)
                self.assertEqual(listing["approved"], 0)
                self.assertEqual(listing["documents"][0]["title"], "Old Title")
                self.assertTrue(str(listing["documents"][0]["original_path"]).endswith("DOC-1.txt"))

                # Get
                with urllib.request.urlopen(f"{base}/v1/review/documents/DOC-1", timeout=5) as r:  # noqa: S310
                    doc = json.loads(r.read().decode("utf-8"))
                    tag = r.headers["ETag"]
                self.assertTrue(doc["has_original"])
                self.assertEqual(doc["original_path"], listing["documents"][0]["original_path"])

                # Download original
                with urllib.request.urlopen(f"{base}/v1/review/documents/DOC-1/original", timeout=5) as r:  # noqa: S310
                    self.assertEqual(r.read(), b"original content")

                # Amendments
                req = urllib.request.Request(  # noqa: S310  # loopback test URL
                    f"{base}/v1/review/documents/DOC-1/amendments",
                    data=json.dumps(
                        {
                            "reviewer": "ivan",
                            "edits": [
                                {"page": 1, "block_id": "p1:b1", "field": "text", "value": "New Title"},
                                {
                                    "page": 1,
                                    "block_id": "p1:b2",
                                    "field": "cell_text",
                                    "row": 0,
                                    "col": 1,
                                    "value": "105,50",
                                },
                            ],
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json", "If-Match": tag},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as r:  # noqa: S310  # loopback test URL
                    ares = json.loads(r.read().decode("utf-8"))
                self.assertEqual(ares["count"], 2)

                with urllib.request.urlopen(f"{base}/v1/review/documents/DOC-1", timeout=5) as r:  # noqa: S310
                    tag = r.headers["ETag"]
                # Approve without reviewer fails 400
                bad_req = urllib.request.Request(  # noqa: S310  # loopback test URL
                    f"{base}/v1/review/documents/DOC-1/status",
                    data=json.dumps({"status": "gold_verified", "reviewer": "  "}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "If-Match": tag},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_req, timeout=5)  # noqa: S310  # loopback test URL
                self.assertEqual(ctx.exception.code, 400)

                for scope in (None, "batch", "unspecified"):
                    payload = {"status": "gold_verified", "reviewer": "ivan"}
                    if scope is not None:
                        payload["review_scope"] = scope
                    req = urllib.request.Request(  # noqa: S310
                        f"{base}/v1/review/documents/DOC-1/status",
                        data=json.dumps(payload).encode(),
                        headers={"Content-Type": "application/json", "If-Match": tag},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req, timeout=5)  # noqa: S310
                    self.assertEqual(ctx.exception.code, 400)
                self.assertEqual(store.list_documents()["approved"], 0)

                # Individual review succeeds and updates SHA256SUMS
                ok_req = urllib.request.Request(  # noqa: S310  # loopback test URL
                    f"{base}/v1/review/documents/DOC-1/status",
                    data=json.dumps(
                        {"status": "gold_verified", "reviewer": "ivan", "review_scope": "individual"}
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json", "If-Match": tag},
                    method="POST",
                )
                with urllib.request.urlopen(ok_req, timeout=5) as r:  # noqa: S310  # loopback test URL
                    sres = json.loads(r.read().decode("utf-8"))
                self.assertEqual(sres["status"], "gold_verified")
                self.assertTrue(sres["human_verified"])
                self.assertEqual(verify_sha256sums(snaps_dir, recursive=True), 1)
                self.assertEqual(store.list_documents()["approved"], 1)
                self.assertEqual(len(filter_approved_gold([store.get_document("DOC-1")["snapshot"]])), 1)
                store.apply_amendments(
                    "DOC-1",
                    [{"page": 1, "block_id": "p1:b1", "field": "text", "value": "Changed"}],
                    reviewer="ivan",
                    revision=store.get_document("DOC-1")["revision"],
                )
                self.assertEqual(store.list_documents()["approved"], 0)
                self.assertEqual(filter_approved_gold([store.get_document("DOC-1")["snapshot"]]), [])

                # Discrepancy doc requires explicit checkbox, notes remain optional.
                (unpacked_dir / "common/DOC-DISC.txt").write_bytes(b"original content")
                disc_snap = _sample_snap("DOC-DISC")
                disc_snap["provenance"]["discrepancies"] = [
                    {"type": "reader_gap", "part": "sheet1", "reason": "biff_drawing_or_note"}
                ]
                save_snapshot(snaps_dir, disc_snap, compressed=True, subdir="common", update_manifest=True)
                revision = store.get_document("DOC-DISC")["revision"]
                with self.assertRaisesRegex(ValueError, "cannot_approve_with_discrepancies"):
                    store.set_status(
                        "DOC-DISC", "gold_verified", reviewer="ivan", review_scope="individual", revision=revision
                    )
                res_disc = store.set_status(
                    "DOC-DISC",
                    "gold_verified",
                    reviewer="ivan",
                    review_scope="individual",
                    notes="",
                    allow_with_discrepancies=True,
                    revision=revision,
                )
                self.assertEqual(res_disc["status"], "gold_verified")
                self.assertTrue(res_disc["human_verified"])
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=5)

    def test_office_rtf_render_endpoint(self) -> None:
        import shutil

        if not (shutil.which("soffice") or shutil.which("libreoffice")):
            self.skipTest("soffice not installed")
        with Scratch() as tmp:
            root = Path(tmp)
            snaps_dir = root / "snapshots"
            unpacked_dir = root / "unpacked"
            (unpacked_dir / "common").mkdir(parents=True)
            (unpacked_dir / "common/DOC-RTF.rtf").write_bytes(rb"{\rtf1\ansi Hello Office Preview\par}")
            save_snapshot(
                snaps_dir,
                _sample_snap("DOC-RTF", source=(unpacked_dir / "common/DOC-RTF.rtf").read_bytes()),
                compressed=True,
                subdir="common",
                update_manifest=True,
            )

            index_path = root / "index.json"
            index_path.write_text(json.dumps({"rows": [{"code": "DOC-RTF", "format": "rtf"}]}), encoding="utf-8")

            store = SnapshotArchiveReviewStore(snaps_dir, unpacked_dir, index_path=index_path)
            srv = create_review_server(store, host="127.0.0.1", port=0)
            assert isinstance(srv, ThreadingHTTPServer)
            port = srv.server_port
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                base = f"http://127.0.0.1:{port}"
                render_url = f"{base}/v1/review/documents/DOC-RTF/pages/1/render?dpi=150"
                with urllib.request.urlopen(render_url, timeout=60) as r:  # noqa: S310
                    data = r.read()
                    self.assertEqual(r.status, 200)
                    self.assertEqual(r.headers.get("Content-Type"), "image/png")
                    self.assertEqual(r.headers.get("X-Render-Pages"), "1")
                    self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))

                with urllib.request.urlopen(f"{base}/v1/review/documents/DOC-RTF/overlays", timeout=60) as r:  # noqa: S310
                    ov = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(ov["schema"], "review-preview-overlays/1")
                    self.assertEqual(ov["doc_id"], "DOC-RTF")
                    self.assertEqual(ov["total_pages"], 1)
                    self.assertEqual(len(ov["pages"]), 1)
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=5)

    def test_visual_and_office_overlays_alignment(self) -> None:
        from adapters.host.review.office_overlays import (
            align_snapshot_to_pdf_spans,
            build_visual_preview_overlays,
        )

        snap = _sample_snap("OV-1")
        snap["pages"][0]["blocks"].append(
            {
                "block_id": "p1:hidden",
                "role": "paragraph",
                "bbox": [0.0, 0.0, 100.0, 100.0],
                "text": "Old Title",
                "visibility": "hidden",
                "criticality": "normal",
            }
        )
        vis = build_visual_preview_overlays("OV-1", snap)
        self.assertEqual(vis["schema"], "review-preview-overlays/1")
        self.assertEqual(vis["total_pages"], 1)
        self.assertEqual([b["block_id"] for b in vis["pages"][0]["boxes"]], ["p1:b1", "p1:b2", "p1:hidden"])

        pdf_spans = {
            "pages": [
                {
                    "page": 1,
                    "width_mpt": 595000.0,
                    "height_mpt": 842000.0,
                    "spans": [
                        {"text": "Old", "bbox": [50000.0, 40000.0, 80000.0, 52000.0]},
                        {"text": "Title", "bbox": [84000.0, 40000.0, 120000.0, 52000.0]},
                        {"text": "Item", "bbox": [50000.0, 80000.0, 90000.0, 92000.0]},
                        {"text": "100,00", "bbox": [150000.0, 80000.0, 200000.0, 92000.0]},
                    ],
                }
            ]
        }
        aligned = align_snapshot_to_pdf_spans("OV-1", snap, pdf_spans)
        self.assertEqual(aligned["total_pages"], 1)
        boxes = {b["block_id"]: b for b in aligned["pages"][0]["boxes"]}
        self.assertIn("p1:b1", boxes)
        self.assertIn("p1:b2", boxes)
        self.assertEqual(boxes["p1:b2"]["row"], 0)
        self.assertNotIn("p1:hidden", boxes)
        self.assertLess(boxes["p1:b1"]["bbox"][1], boxes["p1:b2"]["bbox"][1])

    def test_office_overlay_alignment_recovers_past_hidden_noise_and_repeated_digits(self) -> None:
        from adapters.host.review.office_overlays import OverlayAlignmentPolicy, align_snapshot_to_pdf_spans

        spans_p1 = [
            {"text": "1", "bbox": [10000.0, 20000.0, 20000.0, 30000.0]},
            {"text": "2", "bbox": [30000.0, 20000.0, 40000.0, 30000.0]},
            {"text": "Раздел", "bbox": [10000.0, 60000.0, 50000.0, 72000.0]},
            {"text": "подготовки", "bbox": [52000.0, 60000.0, 110000.0, 72000.0]},
            {"text": "100", "bbox": [200000.0, 60000.0, 230000.0, 72000.0]},
        ]
        # Page 2 repeats header digits and has a gap of unrelated text before final row.
        noise = [{"text": f"шум{i}", "bbox": [10000.0, 10000.0, 20000.0, 20000.0]} for i in range(120)]
        spans_p2 = [
            {"text": "1", "bbox": [10000.0, 20000.0, 20000.0, 30000.0]},
            {"text": "2", "bbox": [30000.0, 20000.0, 40000.0, 30000.0]},
            *noise,
            {"text": "Итого", "bbox": [10000.0, 500000.0, 50000.0, 512000.0]},
            {"text": "по", "bbox": [52000.0, 500000.0, 70000.0, 512000.0]},
            {"text": "смете", "bbox": [72000.0, 500000.0, 110000.0, 512000.0]},
            {"text": "999", "bbox": [200000.0, 500000.0, 230000.0, 512000.0]},
        ]
        snap = {
            "schema": "reference-snapshot/1",
            "snapshot_id": "WIDE-1",
            "source_sha": "a" * 64,
            "family_id": "fam_w",
            "cohort": "validation",
            "status": "silver",
            "provenance": {"generator": "reader-worker/1"},
            "pages": [
                {
                    "page": 1,
                    "width_mpt": 595000.0,
                    "height_mpt": 842000.0,
                    "blocks": [
                        {
                            "block_id": "sheet1:table",
                            "role": "table",
                            "bbox": [0.0, 0.0, 595000.0, 842000.0],
                            "text": "Sheet1",
                            "visibility": "visible",
                            "criticality": "critical",
                            "table": {
                                "rows": 5,
                                "cols": 3,
                                "cells": [
                                    {"row": 0, "col": 0, "text": "Раздел подготовки"},
                                    {"row": 0, "col": 1, "text": "100"},
                                    {"row": 0, "col": 2, "text": "скрытая колонка метаданных"},
                                    {"row": 1, "col": 0, "text": "1"},
                                    {"row": 2, "col": 0, "text": "2"},
                                    {"row": 3, "col": 0, "text": "непечатаемый комментарий строки"},
                                    {"row": 4, "col": 0, "text": "Итого по смете"},
                                    {"row": 4, "col": 1, "text": "999"},
                                ],
                            },
                        }
                    ],
                }
            ],
        }
        policy = OverlayAlignmentPolicy(window_lookahead=40, recovery_lookahead=500)
        aligned = align_snapshot_to_pdf_spans(
            "WIDE-1",
            snap,
            {
                "pages": [
                    {"page": 1, "width_mpt": 595000.0, "height_mpt": 842000.0, "spans": spans_p1},
                    {"page": 2, "width_mpt": 595000.0, "height_mpt": 842000.0, "spans": spans_p2},
                ]
            },
            policy=policy,
        )
        p1_rows = {b["row"] for b in aligned["pages"][0]["boxes"] if b.get("row") is not None}
        p2_rows = {b["row"] for b in aligned["pages"][1]["boxes"] if b.get("row") is not None}
        self.assertIn(0, p1_rows)
        self.assertIn(4, p2_rows)

    def test_hidden_rows_endpoint_reads_xlsx_and_enforces_guards(self) -> None:
        import zipfile

        with Scratch() as tmp:
            root = Path(tmp)
            snaps_dir = root / "snapshots"
            unpacked_dir = root / "unpacked"
            (unpacked_dir / "estimates").mkdir(parents=True)
            xlsx_path = unpacked_dir / "estimates/XLS-HR-1.xlsx"
            with zipfile.ZipFile(xlsx_path, "w") as zf:
                zf.writestr(
                    "xl/workbook.xml",
                    '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                    '<sheets><sheet name="S1" sheetId="1" r:id="rId1"/></sheets></workbook>',
                )
                zf.writestr(
                    "xl/_rels/workbook.xml.rels",
                    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
                )
                zf.writestr(
                    "xl/sharedStrings.xml",
                    '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                    "<si><t>Hidden label</t></si></sst>",
                )
                zf.writestr(
                    "xl/worksheets/sheet1.xml",
                    '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
                    '<row r="1"><c r="A1"><v>1</v></c></row>'
                    '<row r="2" hidden="1"><c r="A2" t="s"><v>0</v></c><c r="B2"><v>0</v></c></row>'
                    '<row r="3" hidden="1"><c r="A3" t="e"><v>#N/A</v></c></row>'
                    "</sheetData></worksheet>",
                )
            save_snapshot(
                snaps_dir,
                _sample_snap("XLS-HR-1", source=xlsx_path.read_bytes()),
                compressed=True,
                subdir="estimates",
                update_manifest=True,
            )
            index_path = root / "index.json"
            index_path.write_text(json.dumps({"rows": [{"code": "XLS-HR-1", "format": "xlsx"}]}), encoding="utf-8")
            store = SnapshotArchiveReviewStore(snaps_dir, unpacked_dir, index_path=index_path)
            token = secrets.token_hex(8)
            srv = create_review_server(store, host="127.0.0.1", port=0, auth_token=token)
            assert isinstance(srv, ThreadingHTTPServer)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                base = f"http://127.0.0.1:{srv.server_port}"
                # Missing token -> 401
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(  # noqa: S310
                        f"{base}/v1/review/documents/XLS-HR-1/hidden-rows?part=sheet1&row_start=1&row_end=2",
                        timeout=5,
                    )
                self.assertEqual(ctx.exception.code, 401)
                # Valid request -> returns rows 1..2 (0-based)
                req = urllib.request.Request(  # noqa: S310
                    f"{base}/v1/review/documents/XLS-HR-1/hidden-rows?part=sheet1&row_start=1&row_end=2&limit=10",
                    headers={"X-Unidock-Token": token},
                )
                with urllib.request.urlopen(req, timeout=5) as r:  # noqa: S310
                    payload = json.loads(r.read().decode("utf-8"))
                self.assertEqual(payload["schema"], "review-hidden-rows/1")
                self.assertEqual(payload["total_rows"], 2)
                self.assertEqual(payload["offset"], 0)
                self.assertFalse(payload["truncated"])
                self.assertEqual(payload["rows"][0]["row"], 1)
                self.assertEqual(payload["rows"][0]["cells"][0]["text"], "Hidden label")
                self.assertEqual(payload["rows"][1]["cells"][0]["text"], "#N/A")
                # Pagination: offset + limit + truncated
                pg1 = urllib.request.Request(  # noqa: S310
                    f"{base}/v1/review/documents/XLS-HR-1/hidden-rows?part=sheet1&row_start=1&row_end=2&offset=0&limit=1",
                    headers={"X-Unidock-Token": token},
                )
                with urllib.request.urlopen(pg1, timeout=5) as r:  # noqa: S310
                    p1 = json.loads(r.read().decode("utf-8"))
                self.assertTrue(p1["truncated"])
                self.assertEqual(len(p1["rows"]), 1)
                self.assertEqual(p1["rows"][0]["row"], 1)
                pg2 = urllib.request.Request(  # noqa: S310
                    f"{base}/v1/review/documents/XLS-HR-1/hidden-rows?part=sheet1&row_start=1&row_end=2&offset=1&limit=1",
                    headers={"X-Unidock-Token": token},
                )
                with urllib.request.urlopen(pg2, timeout=5) as r:  # noqa: S310
                    p2 = json.loads(r.read().decode("utf-8"))
                self.assertFalse(p2["truncated"])
                self.assertEqual(p2["offset"], 1)
                self.assertEqual(len(p2["rows"]), 1)
                self.assertEqual(p2["rows"][0]["row"], 2)
                # Invalid range -> 400
                bad = urllib.request.Request(  # noqa: S310
                    f"{base}/v1/review/documents/XLS-HR-1/hidden-rows?part=sheet1&row_start=5&row_end=2",
                    headers={"X-Unidock-Token": token},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    urllib.request.urlopen(bad, timeout=5)  # noqa: S310
                self.assertEqual(ctx2.exception.code, 400)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_hidden_rows_rejects_dtd_and_entity_in_utf8_and_utf16(self) -> None:
        import zipfile

        from adapters.host.review.hidden_rows import read_xlsx_hidden_rows

        wb_xml = (
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="S1" sheetId="1" r:id="rId1"/></sheets></workbook>'
        )
        rels_xml = (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet1.xml"/></Relationships>'
        )
        dtd_sheet = (
            '<?xml version="1.0" encoding="{enc}"?>'
            '<!DOCTYPE worksheet [<!ENTITY xxe "boom">]>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData><row r="1"><c r="A1"><v>&xxe;</v></c></row></sheetData></worksheet>'
        )
        with Scratch() as tmp:
            root = Path(tmp)
            for label, enc in (("utf8", "utf-8"), ("utf16", "utf-16")):
                xlsx_path = root / f"dtd_{label}.xlsx"
                with zipfile.ZipFile(xlsx_path, "w") as zf:
                    zf.writestr("xl/workbook.xml", wb_xml)
                    zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
                    zf.writestr("xl/worksheets/sheet1.xml", dtd_sheet.format(enc=enc).encode(enc))
                with self.assertRaisesRegex(ValueError, "^xml_dtd_forbidden$"):
                    read_xlsx_hidden_rows(xlsx_path, part="sheet1", row_start=0, row_end=5)

            clean_path = root / "clean_ns.xlsx"
            with zipfile.ZipFile(clean_path, "w") as zf:
                zf.writestr("xl/workbook.xml", wb_xml)
                zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
                zf.writestr(
                    "xl/sharedStrings.xml",
                    '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                    "<si><r><t>Hello </t></r><r><t>NS</t></r></si></sst>",
                )
                zf.writestr(
                    "xl/worksheets/sheet1.xml",
                    '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
                    '<row r="1" hidden="1"><c r="A1" t="s"><v>0</v></c></row>'
                    "</sheetData></worksheet>",
                )
            res = read_xlsx_hidden_rows(clean_path, part="sheet1", row_start=0, row_end=2)
            self.assertEqual(res["total_rows"], 1)
            self.assertEqual(res["rows"][0]["cells"][0]["text"], "Hello NS")


if __name__ == "__main__":
    unittest.main()
