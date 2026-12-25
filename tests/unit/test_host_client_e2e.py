"""End-to-end verification of the independent D18 client SDK (Stage 20.2).

Covers: direct document, archive entry with origin chain, lost-response receipt
recovery via host.status, paginated host.read + point/cell read, safe replay
vs conflict, revocation isolation, version replacement with historical pinning,
and idempotent feedback registration.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import unittest

import jsonschema

from adapters.host import (
    AllowlistPolicyHook,
    AuthorityUnavailableError,
    CollectingResultConsumer,
    HostClient,
    ReceiptConflictError,
    SchemaError,
    SourceDeniedError,
    TransportLostError,
    validate_address,
    validate_feedback,
    validate_manifest,
)
from adapters.wire import encode

ROOT = Path(__file__).resolve().parents[2]
_RESPONSE_SCHEMA = jsonschema.Draft202012Validator(
    json.loads((ROOT / "schemas/host/v1/host-response.json").read_bytes())
)
_READ_SCHEMA = jsonschema.Draft202012Validator(
    json.loads((ROOT / "schemas/host/v1/host-read.json").read_bytes())
)


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


class SimulatedD18Server:
    """Strict protocol-conformant in-memory D18 server for independent client E2E tests."""

    def __init__(self, *, allowed_paths: dict[str, list[dict]] | None = None, max_bytes: int = 12 << 20):
        self.space = "01a2ac00-5c88-7055-8251-3cc7e8841053"
        self.reader_sha = _sha(b"reader/1")
        self.epoch = 1
        self.allowed_paths = allowed_paths or {}
        self.max_bytes = max_bytes
        self.revoked_paths: set[tuple[str, str, str, str | None]] = set()
        self.acquisitions: dict[tuple[str, str], dict] = {}
        self.revisions: dict[str, dict] = {}
        self.snapshots: dict[str, dict] = {}
        self.docs: dict[tuple[str, str], str] = {}
        self.feedback_log: dict[tuple[str, str], tuple[str, dict]] = {}
        self.lose_next_ingest = False
        self.offline = False
        self._seq = 0

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq}"

    def _req_sha(self, source: str, manifest: dict) -> str:
        return hashlib.sha256(encode(["host-ingest/1", source, manifest])).hexdigest()

    def _is_revoked(self, source: str, manifest: dict) -> bool:
        ext = manifest["external"]
        if (source, ext["kind"], ext["object_key"], ext["version_key"]) in self.revoked_paths:
            return True
        if (source, ext["kind"], ext["object_key"], None) in self.revoked_paths:
            return True
        for step in manifest["origin"]:
            if (source, step["kind"], step["id"], step["version"]) in self.revoked_paths:
                return True
        return False

    def _error(self, op_id: str, code: str, retry: str = "none") -> dict:
        reply = dict(v=1, id=op_id, status="error", data=None, error=code, retry=retry, epoch=self.epoch)
        if op_id == "read":
            _READ_SCHEMA.validate(reply)
        else:
            _RESPONSE_SCHEMA.validate(reply)
        return reply

    def _cursor_checksum(self, req_sha: str, snap: str, ordinal: int, block: int, index: int) -> str:
        return hashlib.sha256(
            encode(["host-read/1", self.space, req_sha, snap, ordinal, block, index])
        ).hexdigest()

    def revoke(self, source: str, kind: str, key: str, version: str | None = None) -> None:
        self.revoked_paths.add((source, kind, key, version))
        self.epoch += 1

    def ingest(self, source: str, manifest: dict, data: bytes) -> dict:
        if self.offline:
            return self._error("send", "Unavailable", retry="lookup")
        try:
            checked = validate_manifest(manifest)
        except SchemaError:
            return self._error("send", "BadSchema")
        if len(data) > self.max_bytes or checked["bytes"] > self.max_bytes:
            return self._error("send", "Limit")
        if len(data) != checked["bytes"] or _sha(data) != checked["sha"]:
            return self._error("send", "Conflict")
        if self._is_revoked(source, checked):
            return self._error("send", "Denied")
        occ = checked["external"]["occurrence"]
        if occ != "direct" and self.allowed_paths.get(occ) != checked["origin"]:
            return self._error("send", "Denied")

        req_sha = self._req_sha(source, checked)
        acq_key = (source, checked["delivery_key"])
        if acq_key in self.acquisitions:
            old = self.acquisitions[acq_key]
            if old["request_sha"] != req_sha or old["bytes_sha"] != checked["sha"]:
                return self._error("send", "Conflict")
            receipt = old["receipt"]
        else:
            doc_key = (source, checked["external"]["object_key"])
            doc_id = self.docs.setdefault(doc_key, self._next_id("doc"))
            rev_id = self._next_id("rev")
            snap_id = self._next_id("snap")
            rows = json.loads(data.decode("utf-8"))["rows"]
            parts = []
            for p_idx, p in enumerate(rows):
                part_id = p["part"]
                state = p.get("state", "stored")
                items = []
                for r_idx, row in enumerate(p.get("records", []), 1):
                    ref = f"{part_id}-row{r_idx}" if part_id != "sheet1" else f"row{r_idx}"
                    addr = {
                        "v": 1,
                        "space": self.space,
                        "rev": rev_id,
                        "snap": snap_id,
                        "part": part_id,
                        "ref": ref,
                        "selector": {"kind": "record", "path": [str(r_idx)]},
                    }
                    validate_address(addr)
                    items.append({"address": addr, "value": row})
                parts.append(
                    {
                        "meta": {
                            "id": part_id,
                            "ordinal": p_idx,
                            "state": state,
                            "blocks": 1 if items else 0,
                            "reason": p.get("reason"),
                            "name": p.get("name", part_id),
                            "visibility": "visible",
                            "format": p.get("format", "xlsx"),
                            "date1904": False,
                        },
                        "items": items,
                    }
                )
            self.revisions[rev_id] = {
                "doc": doc_id,
                "rev": rev_id,
                "source": source,
                "manifest": checked,
                "version_no": checked["version_no"],
                "snap": snap_id,
            }
            self.snapshots[snap_id] = {"rev": rev_id, "snap": snap_id, "parts": parts}
            receipt = {
                "state": "accepted",
                "doc": doc_id,
                "rev": rev_id,
                "request_sha": req_sha,
                "replica_alive": True,
            }
            self.acquisitions[acq_key] = {
                "request_sha": req_sha,
                "bytes_sha": checked["sha"],
                "manifest": checked,
                "receipt": receipt,
            }

        if self.lose_next_ingest:
            self.lose_next_ingest = False
            raise TransportLostError("simulated_lost_reply", code="Unavailable", retry="lookup")

        reply = dict(v=1, id="send", status="ok", data=receipt, error=None, retry="none", epoch=self.epoch)
        _RESPONSE_SCHEMA.validate(reply)
        return reply

    def status(self, source: str, manifest: dict) -> dict:
        if self.offline:
            return self._error("status", "Unavailable", retry="lookup")
        try:
            checked = validate_manifest(manifest)
        except SchemaError:
            return self._error("status", "BadSchema")
        if self._is_revoked(source, checked):
            return self._error("status", "Denied")
        acq_key = (source, checked["delivery_key"])
        old = self.acquisitions.get(acq_key)
        if old is None:
            data = {"state": "absent"}
        elif old["request_sha"] != self._req_sha(source, checked):
            return self._error("status", "Conflict")
        else:
            data = old["receipt"]
        reply = dict(v=1, id="status", status="ok", data=data, error=None, retry="none", epoch=self.epoch)
        _RESPONSE_SCHEMA.validate(reply)
        return reply

    def read(self, source: str, receipt: dict, query: dict) -> dict:
        if self.offline:
            return self._error("read", "Unavailable")
        rev = self.revisions.get(receipt.get("rev"))
        if rev is None or rev["source"] != source:
            return self._error("read", "Denied")
        if self._is_revoked(source, rev["manifest"]):
            return self._error("read", "Denied")
        if receipt["request_sha"] != self._req_sha(source, rev["manifest"]):
            return self._error("read", "Denied")

        if "page" in query:
            page_req = query["page"]
            limit = page_req["limit"]
            after = page_req.get("after")
            snap_id = after["snap"] if after else rev["snap"]
            snap = self.snapshots.get(snap_id)
            if snap is None or snap["rev"] != rev["rev"]:
                return self._error("read", "Denied")
            if after is not None:
                expected_cs = self._cursor_checksum(
                    receipt["request_sha"], snap_id, after["ordinal"], after["block"], after["index"]
                )
                if after["checksum"] != expected_cs:
                    return self._error("read", "Denied")
                ordinal, index = after["ordinal"], after["index"]
            else:
                ordinal, index = 0, 0
            part_entry = snap["parts"][ordinal]
            items = part_entry["items"]
            chunk = items[index : index + limit]
            if index + limit < len(items):
                next_cur = {
                    "snap": snap_id,
                    "ordinal": ordinal,
                    "block": 0,
                    "index": index + limit,
                    "checksum": self._cursor_checksum(
                        receipt["request_sha"], snap_id, ordinal, 0, index + limit
                    ),
                }
            elif ordinal + 1 < len(snap["parts"]):
                next_cur = {
                    "snap": snap_id,
                    "ordinal": ordinal + 1,
                    "block": 0,
                    "index": 0,
                    "checksum": self._cursor_checksum(
                        receipt["request_sha"], snap_id, ordinal + 1, 0, 0
                    ),
                }
            else:
                next_cur = None
            data = {
                "state": "page",
                "space": self.space,
                "snap": snap_id,
                "rev": rev["rev"],
                "reader": self.reader_sha,
                "inventory": "complete",
                "reason": None,
                "expected": len(snap["parts"]),
                "part": part_entry["meta"],
                "items": chunk,
                "next": next_cur,
            }
        else:
            addr = query["address"]
            snap = self.snapshots.get(addr["snap"])
            if (
                snap is None
                or snap["rev"] != rev["rev"]
                or addr["space"] != self.space
                or addr["rev"] != rev["rev"]
            ):
                return self._error("read", "Denied")
            found = None
            for part_entry in snap["parts"]:
                if part_entry["meta"]["id"] != addr["part"]:
                    continue
                for item in part_entry["items"]:
                    base = item["address"]
                    if base["ref"] != addr["ref"]:
                        continue
                    if "cell" in addr["selector"]:
                        cell_key = addr["selector"]["cell"]
                        cell_val = (item["value"].get("cells") or {}).get(cell_key)
                        if cell_val is not None:
                            found = {"address": addr, "value": cell_val}
                    elif base["selector"] == addr["selector"]:
                        found = item
            if found is None:
                return self._error("read", "Denied")
            data = {
                "state": "item",
                "space": self.space,
                "snap": snap["snap"],
                "rev": rev["rev"],
                "reader": self.reader_sha,
                "inventory": "complete",
                "reason": None,
                "expected": len(snap["parts"]),
                "item": found,
            }
        reply = dict(v=1, id="read", epoch=self.epoch, retry="none", status="ok", error=None, data=data)
        _READ_SCHEMA.validate(reply)
        return reply

    def feedback(self, source: str, receipt: dict, payload: dict) -> dict:
        rev = self.revisions.get(receipt.get("rev"))
        if rev is None or rev["source"] != source or self._is_revoked(source, rev["manifest"]):
            return self._error("feedback", "Denied")
        try:
            checked = validate_feedback(payload)
        except SchemaError:
            return self._error("feedback", "BadSchema")
        digest = _sha(encode(checked))
        key = (source, checked["command"])
        if key in self.feedback_log:
            old_digest, old_data = self.feedback_log[key]
            if old_digest != digest:
                return self._error("feedback", "Conflict")
            return {"status": "ok", "data": old_data}
        data = {"issue": self._next_id("issue"), "state": "open", "command": checked["command"]}
        self.feedback_log[key] = (digest, data)
        return {"status": "ok", "data": data}


class _BoundTransport:
    def __init__(self, server: SimulatedD18Server, source: str):
        self.server = server
        self.source = source

    def ingest(self, manifest: dict, data: bytes) -> dict:
        return self.server.ingest(self.source, manifest, data)

    def status(self, manifest: dict) -> dict:
        return self.server.status(self.source, manifest)

    def read(self, receipt: dict, query: dict) -> dict:
        return self.server.read(self.source, receipt, query)

    def feedback(self, receipt: dict, payload: dict) -> dict:
        return self.server.feedback(self.source, receipt, payload)


class IndependentClientE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        self.origin = [
            {"kind": "bundle", "id": "root", "version": "a", "inventory": "inv1", "ordinal": 1},
            {"kind": "bundle", "id": "inner", "version": "b", "inventory": "inv2", "ordinal": 0},
        ]
        self.server = SimulatedD18Server(allowed_paths={"slot": self.origin})
        self.policy = AllowlistPolicyHook(allowed_paths={"slot": self.origin})
        self.host = HostClient(_BoundTransport(self.server, "host"), policy=self.policy)
        self.local = HostClient(_BoundTransport(self.server, "local"), policy=self.policy)

    def _payload(self, value: str, *, include_gap: bool = False) -> bytes:
        rows = [
            {
                "part": "sheet1",
                "name": "Лист1",
                "records": [
                    {"row": 1, "cells": {"A1": {"cache": {"lexeme": value}}}},
                    {"row": 2, "cells": {"B2": {"cache": {"lexeme": "1200,50"}}}},
                ],
            }
        ]
        if include_gap:
            rows.append(
                {
                    "part": "sheet2",
                    "state": "gap",
                    "reason": "biff_formula_projection",
                    "records": [],
                }
            )
        return encode({"rows": rows})

    def test_full_independent_client_lifecycle(self) -> None:
        # 1. Direct document with explicit rights.
        local_manifest, local_bytes = self.local.builder.build_direct(
            self._payload("direct-v1"), object_key="local_doc", delivery_key="local_dk1"
        )
        local_receipt = self.local.ingest(local_manifest, local_bytes)
        self.assertEqual(local_receipt["state"], "accepted")

        # 2. Archive entry with multi-step origin chain.
        arch_bytes = self._payload("archive-v1", include_gap=True)
        arch_manifest, arch_bytes = self.host.builder.build_archive_entry(
            arch_bytes,
            object_key="arch_doc",
            version_key="vk1",
            occurrence="slot",
            origin=self.origin,
            version_no=1,
            delivery_key="arch_dk1",
        )

        # 3. Lost-response recovery via host.status with identical key/request_sha.
        self.server.lose_next_ingest = True
        with self.assertRaises(TransportLostError):
            self.host.ingest(arch_manifest, arch_bytes)
        recovered = self.host.recover_receipt(arch_manifest)
        self.assertIsNotNone(recovered)
        assert recovered is not None
        self.assertEqual(recovered["state"], "accepted")

        # 4. Safe replay vs conflicting bytes under same delivery_key.
        replayed = self.host.ingest(arch_manifest, arch_bytes)
        self.assertEqual(replayed, recovered)
        conflict_manifest = dict(arch_manifest, bytes=len(b"other"), sha=_sha(b"other"))
        with self.assertRaises(ReceiptConflictError):
            self.host.ingest(conflict_manifest, b"other")

        # 5. Cross-source isolation.
        with self.assertRaises(SourceDeniedError):
            self.local.read_page(recovered)

        # 6. Paginated host.read walk + point record & cell reads.
        consumer = CollectingResultConsumer()
        summary = self.host.read_all(recovered, consumer, limit=1, poll_interval_s=0.0)
        self.assertEqual(summary["items"], 2)
        self.assertEqual(summary["gaps"], 1)
        self.assertEqual(consumer.gaps[0]["reason"], "biff_formula_projection")

        first_addr = consumer.items[0]["address"]
        point = self.host.read_address(recovered, first_addr)
        self.assertEqual(point["item"]["value"]["cells"]["A1"]["cache"]["lexeme"], "archive-v1")
        cell_addr = dict(first_addr, selector={"cell": "A1"})
        cell_point = self.host.read_address(recovered, cell_addr)
        self.assertEqual(cell_point["item"]["value"]["cache"]["lexeme"], "archive-v1")

        # 7. Version replacement (v1 -> v2) keeps historical v1 pinned address intact.
        v2_manifest, v2_bytes = self.host.builder.build_archive_entry(
            self._payload("archive-v2"),
            object_key="arch_doc",
            version_key="vk2",
            occurrence="slot",
            origin=self.origin,
            version_no=2,
            delivery_key="arch_dk2",
        )
        v2_receipt = self.host.ingest(v2_manifest, v2_bytes)
        self.assertNotEqual(v2_receipt["rev"], recovered["rev"])
        self.assertEqual(
            self.host.read_address(recovered, first_addr)["item"]["value"]["cells"]["A1"]["cache"]["lexeme"],
            "archive-v1",
        )
        v2_consumer = CollectingResultConsumer()
        self.host.read_all(v2_receipt, v2_consumer, poll_interval_s=0.0)
        self.assertEqual(
            v2_consumer.items[0]["value"]["cells"]["A1"]["cache"]["lexeme"], "archive-v2"
        )

        # 8. Feedback / amendment registration, idempotent replay, and conflict detection.
        fb_payload = {
            "v": 1,
            "command": "fb-cmd-1",
            "run": "run-1",
            "window": 0,
            "item": "item-1",
            "category": "ocr",
            "reason": "comma_error",
            "proposal": "1200.50",
        }
        fb1 = self.host.register_feedback(v2_receipt, fb_payload)
        fb2 = self.host.register_feedback(v2_receipt, fb_payload)
        self.assertEqual(fb1, fb2)
        with self.assertRaises(ReceiptConflictError):
            self.host.register_feedback(v2_receipt, dict(fb_payload, proposal="9999.00"))

        # 9. Revocation blocks revoked path while keeping unrelated direct grant readable.
        self.server.revoke("host", "bundle", "root", "a")
        with self.assertRaises(SourceDeniedError):
            self.host.read_page(recovered)
        with self.assertRaises(SourceDeniedError):
            self.host.read_page(v2_receipt)
        with self.assertRaises(SourceDeniedError):
            self.host.ingest(arch_manifest, arch_bytes)
        local_consumer = CollectingResultConsumer()
        self.assertEqual(self.local.read_all(local_receipt, local_consumer, poll_interval_s=0.0)["items"], 2)

        # 10. Authority outage maps to AuthorityUnavailableError.
        self.server.offline = True
        with self.assertRaises(AuthorityUnavailableError):
            self.local.read_page(local_receipt)


if __name__ == "__main__":
    unittest.main()
