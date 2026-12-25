"""End-to-end verification of the independent D18 client SDK.

Covers: direct document, archive entry with origin chain, lost-response receipt
recovery via host.status, paginated host.read + point/cell read, safe replay
vs conflict, revocation isolation, version replacement with historical pinning,
and idempotent feedback registration.
"""
from __future__ import annotations

import unittest

from adapters.host import (
    AllowlistPolicyHook,
    AuthorityUnavailableError,
    CollectingResultConsumer,
    HostClient,
    ReceiptConflictError,
    SourceDeniedError,
    TransportLostError,
)
from adapters.wire import encode
from tests.unit.host_sim import BoundTransport, SimulatedD18Server, _sha


class IndependentClientE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        self.origin = [
            {"kind": "bundle", "id": "root", "version": "a", "inventory": "inv1", "ordinal": 1},
            {"kind": "bundle", "id": "inner", "version": "b", "inventory": "inv2", "ordinal": 0},
        ]
        self.server = SimulatedD18Server(allowed_paths={"slot": self.origin})
        self.policy = AllowlistPolicyHook(allowed_paths={"slot": self.origin})
        self.host = HostClient(BoundTransport(self.server, "host"), policy=self.policy)
        self.local = HostClient(BoundTransport(self.server, "local"), policy=self.policy)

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
