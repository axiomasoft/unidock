"""Contract between the disposable OCR benchmark and the trial operator commands."""

import json
import socket
import struct
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from adapters.ocr.service import socket_server
from benchmarks.ocr import ocr_layer as trial
from ops.scratch import Scratch


class TrialLayerTest(unittest.TestCase):
    def setUp(self):
        self.address = {"snap": "s1", "part": "part1", "ref": "part1-row1"}
        self.status = {
            "layer": "ocr",
            "method": "a" * 64,
            "sha256": "b" * 64,
            "address": self.address,
            "page": 1,
            "state": "done",
            "quality": "silver",
        }

    def test_run_uses_the_structural_page_and_respects_the_cap(self):
        with Scratch() as tmp, patch.object(trial, "app", return_value=self.status) as invoke:
            folder = Path(tmp)
            row = {"details": "export", "snap": "s1", "items": 2}
            pages = []
            for n in (1, 2):
                item = {"address": self.address, "value": {"page": n}}
                pages.append(json.dumps({"part": {"reason": "pdf_structure_only"}, "items": [item]}))
            (folder / "export").write_text("\n".join(pages))
            self.assertEqual(list(trial._run_pages(folder, [row], 1)), [self.status])
            invoke.assert_called_once_with("library", "local", "ocr", "run", "s1", "1", timeout=330)
            invoke.return_value = dict(self.status, state="unavailable")
            with self.assertRaisesRegex(ValueError, "OCR publication"):
                list(trial._run_pages(folder, [row], 1))

    def test_read_checks_every_page_not_only_first_chunk(self):
        def chunk(name, row, following):
            item = {"observation": {"kind": name}, "method": self.status["method"], "row": row}
            return dict(self.status, items=[item], next=following)

        first, last = chunk("region", 1, 2), chunk("word", 2, None)
        with patch.object(trial, "app", side_effect=[first, last]) as invoke:
            self.assertEqual(trial._points(self.status), {"region": first["items"][0], "word": last["items"][0]})
            invoke.assert_called_with("library", "local", "ocr", "read", "s1", "1", self.status["method"], "2")
        for bad in [dict(last, sha256="wrong"), dict(last, next=2), dict(last, method="wrong")]:
            with patch.object(trial, "app", side_effect=[first, bad]), self.assertRaises(ValueError):
                trial._points(self.status)

    def test_denial_is_not_a_transport_failure(self):
        for message in ["Denied", "Unavailable"]:
            error = subprocess.CalledProcessError(1, ["test"], output="", stderr=f"Error: {message}\n")
            with patch.object(trial, "app", side_effect=error):
                if message == "Denied":
                    trial._expect_denied("host", self.status)
                else:
                    with self.assertRaises(ValueError):
                        trial._expect_denied("host", self.status)

    def test_server_forwards_explicit_observation_version_and_rejects_bad_versions(self):
        pdf = b"%PDF-1.7"
        method = "00" * 32
        request = dict(
            v=1,
            method=method,
            bytes=len(pdf),
            sha=socket_server.worker.sha(pdf),
            object=[1, 0],
            rotate=0,
            page=1,
            images=[],
        )
        for version in (None, 1, 2, 3, True, "2"):
            client, peer = socket.socketpair()
            if version is not None:
                request["wire_version"] = version
            frame = socket_server.worker.encode(request)
            with (
                self.subTest(version=version),
                client,
                peer,
                patch.object(socket_server, "observe_page", return_value=SimpleNamespace(records=[])) as observe,
            ):
                client.sendall(struct.pack(">I", len(frame)) + frame + pdf)
                if version is None or (type(version) is int and version in (1, 2)):
                    socket_server.handle(peer, method, [])
                    self.assertEqual(observe.call_args.kwargs["wire_version"], version or 2)
                else:
                    with self.assertRaises(ValueError):
                        socket_server.handle(peer, method, [])
                    observe.assert_not_called()

    def test_operator_frame_is_verified_before_pdf_and_preserves_every_segment(self):
        pdf = b"%PDF-1.7"
        method = "00" * 32
        encode = socket_server.worker.encode
        sha = socket_server.worker.sha
        operators = {"channel_a_segments": [[1, 2, 3, 4]] * 4000}
        payload = encode(operators)
        self.assertGreater(len(payload), 32768)
        request = dict(
            v=1,
            wire_version=2,
            method=method,
            bytes=len(pdf),
            sha=sha(pdf),
            object=[1, 0],
            rotate=0,
            page=1,
            images=[],
            operator_bytes=len(payload),
            operator_sha=sha(payload),
        )
        for changes in (
            {"operator_sha": method},
            {"operators": {}},
            {"operator_bytes": True},
            {"operator_bytes": (1 << 20) + 1},
            {"wire_version": 1},
            {},
        ):
            client, peer = socket.socketpair()
            frame = encode(request | changes)
            with (
                self.subTest(changes=changes),
                client,
                peer,
                patch.object(socket_server, "observe_page", return_value=SimpleNamespace(records=[])) as observe,
            ):
                client.sendall(struct.pack(">I", len(frame)) + frame + payload + pdf)
                client.shutdown(socket.SHUT_WR)
                if changes:
                    with self.assertRaises(ValueError):
                        socket_server.handle(peer, method, [])
                    observe.assert_not_called()
                else:
                    socket_server.handle(peer, method, [])
                    decoded = observe.call_args.args[1]
                    self.assertEqual(decoded["operators"], operators)
                    self.assertNotIn("operator_sha", decoded)
                    self.assertNotIn("operator_bytes", decoded)
