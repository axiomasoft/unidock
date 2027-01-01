"""Controlled failures at the table, engine and Unix socket boundaries."""

import os
import socket
import struct
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from adapters.ocr.engines.registry import EngineRequest, TesseractEngine
from adapters.ocr.service import page_pipeline, socket_server
from ops.scratch import Scratch


class OcrErrorBoundaryTests(unittest.TestCase):
    def observe(self, failure: Exception | None = None) -> list[str]:
        def prepared(path, n, preview, request, region, rows, readings, gaps, **kwargs):
            readings["prepared"] = [(2, {})]
            region.update(object=request["object"], rotate=0)
            return {"correction_cw": 0}, None, None, False

        with (
            patch.object(page_pipeline.worker, "inventory", return_value={"pages": 1, "renderer": 1, "gaps": []}),
            patch.object(page_pipeline.worker, "render", return_value=({}, None)),
            patch.object(page_pipeline, "_run_page_modes", side_effect=prepared),
            patch.object(page_pipeline, "table", side_effect=failure, return_value=[]),
        ):
            result = page_pipeline.observe_page(Path("dummy.pdf"), {"page": 1, "object": [1, 0], "rotate": 0})
        return result.records[0]["gaps"]

    def test_absence_outage_and_bug_are_distinct(self):
        self.assertEqual(self.observe(), [])
        self.assertEqual(self.observe(TimeoutError("timeout")), ["table_unavailable"])
        with self.assertLogs("adapters.ocr.service.page_pipeline", level="ERROR") as captured:
            self.assertEqual(self.observe(TypeError("private bytes")), ["internal_error"])
        self.assertIn("table", captured.output[0])
        self.assertIn("internal_error", captured.output[0])
        self.assertNotIn("private bytes", str(captured.output))
        self.assertIsNone(captured.records[0].exc_info)

    def test_registry_does_not_disguise_programming_errors_as_unavailable(self):
        request = EngineRequest("a" * 64, 1, None, 300, None, None)
        engine = TesseractEngine()
        with patch.object(page_pipeline.worker, "tesseract", side_effect=FileNotFoundError("missing")):
            self.assertEqual(engine.run(request).status, "ENGINE_UNAVAILABLE")
        with (
            patch.object(page_pipeline.worker, "tesseract", side_effect=TypeError("private bytes")),
            self.assertRaises(TypeError),
        ):
            engine.run(request)

    def test_malformed_headers_are_invalid_requests_not_programming_errors(self):
        for body in (b"[]", b"{}", b'{"method":"abc","v":1,"bytes":"1"}'):
            client, peer = socket.socketpair()
            with self.subTest(body=body), client, peer:
                client.sendall(struct.pack(">I", len(body)) + body)
                with self.assertRaises(ValueError):
                    socket_server.handle(peer, "00" * 32, [])

    def test_successful_socket_responses_share_the_limit(self):
        stats: list[dict] = []
        method = "00" * 32
        pdf = b"%PDF-1.7"
        for page in (1, 2, 3):
            frame = socket_server.worker.encode(
                dict(
                    v=1,
                    method=method,
                    bytes=len(pdf),
                    sha=socket_server.worker.sha(pdf),
                    object=[page, 0],
                    rotate=0,
                    page=page,
                    images=[],
                )
            )
            client, peer = socket.socketpair()
            with (
                client,
                peer,
                patch.object(socket_server, "MAX_RECENT_REQUESTS", 2),
                patch.object(socket_server, "observe_page", return_value=SimpleNamespace(records=[])),
            ):
                client.sendall(struct.pack(">I", len(frame)) + frame + pdf)
                socket_server.handle(peer, method, stats)
        self.assertEqual([entry["page"] for entry in stats], [2, 3])

    def test_socket_internal_error_is_sanitized_and_history_is_bounded(self):
        with Scratch() as tmp:
            path = Path(tmp).relative_to(Path.cwd()) / "test.sock"
            faults = [ValueError("private bytes"), OSError("private bytes"), TypeError("private bytes")]
            with (
                patch.object(socket_server, "verify", return_value="00" * 32),
                patch.object(socket_server, "MAX_RECENT_REQUESTS", 2),
                patch.object(socket_server, "handle", side_effect=faults),
                self.assertLogs("adapters.ocr.service.socket_server", level="ERROR") as captured,
                socket_server.serve(path, allowed_uids=frozenset({os.geteuid()})) as stats,
            ):
                for _ in faults:
                    with socket.socket(socket.AF_UNIX) as client:
                        client.settimeout(2)
                        client.connect(str(path))
                        self.assertEqual(client.recv(1), b"")
                self.assertEqual(stats[:], [{"error": "OSError"}, {"error": "internal_error"}])
        self.assertIn("internal_error", str(captured.output))
        self.assertNotIn("private bytes", str(captured.output))
        self.assertIsNone(captured.records[0].exc_info)

    def test_long_runs_keep_aggregates_and_early_failures_after_history_eviction(self):
        from benchmarks.ocr.ocr_layer import _worker_metrics

        with Scratch() as tmp, patch.object(socket_server, "verify", return_value="00" * 32):
            path = Path(tmp).relative_to(Path.cwd()) / "test.sock"
            with socket_server.serve(path) as stats:
                stats.append({"engine_cpu_s": 1, "bytes": 7, "peak_kib": 99})
                sample = {"engine_cpu_s": 2, "bytes": 11, "peak_kib": 3}
                n = socket_server.MAX_RECENT_REQUESTS + 100
                for _ in range(n):
                    stats.append(sample)
                self.assertEqual(len(stats), socket_server.MAX_RECENT_REQUESTS)
                self.assertEqual(
                    _worker_metrics(stats.totals),
                    {"page_calls": n + 1, "bytes": n * 11 + 7, "peak_kib": 99, "engine_cpu_s": 2 * n + 1},
                )
                stats.append({"error": "internal_error"})
                for _ in range(n):
                    stats.append(sample)
                self.assertEqual(stats[:], [sample] * socket_server.MAX_RECENT_REQUESTS)
                self.assertEqual(stats.totals.errors, 1)
                with self.assertRaisesRegex(ValueError, "workers"):
                    _worker_metrics(stats.totals)

    def test_worker_times_go_to_request_bucket_including_renderer(self):
        import io

        from adapters.ocr.engines import worker
        from benchmarks.ocr import measure_pdf

        def run(cmd, **kwargs):
            payload = b"worker_cpu=0.25 0.02 rss=44\n"
            if "stderr" in kwargs:
                kwargs["stderr"].write(payload)
            return SimpleNamespace(stderr=payload, returncode=0)

        with (
            patch.object(worker, "subprocess"),
            patch.object(worker, "run", worker.run),
            patch.object(worker, "_record_stat", worker._record_stat),
            patch.object(worker, "STATS", []),
            patch.object(measure_pdf.subprocess, "run", side_effect=run),
            worker.capture_stats() as bucket,
        ):
            measure_pdf.track_workers()
            worker.subprocess.run(["time", "-f", "rss=%M"], check=False, stderr=io.BytesIO())
            worker._record_stat({"rss_kib": 44})
            worker.subprocess.run(["prlimit", "--", "renderer"], check=False, capture_output=True)
            worker._record_stat({"rss_kib": 0})
            self.assertEqual(worker.STATS, [])
            self.assertEqual([s["cpu_s"] for s in bucket], [0.27, 0.27])
            self.assertEqual([s["rss_kib"] for s in bucket], [44, 44])

    def test_measurement_collects_only_action_calls_when_global_history_is_full(self):
        from adapters.ocr.engines import worker
        from benchmarks.ocr import measure_pdf

        previous = [{"rss_kib": 999, "cpu_s": 100}] * worker._MAX_GLOBAL_STATS
        call = {"rss_kib": 42, "cpu_s": 1}

        def action():
            worker._record_stat(call)
            return "finished"

        with patch.object(worker, "STATS", previous.copy()):
            first = measure_pdf.measure("full", action)
            with worker.capture_stats() as outer:
                second = measure_pdf.measure("nested", action)
            self.assertEqual(outer, [])
            self.assertEqual(worker.STATS, previous)
        for report in (first, second):
            self.assertEqual(report["worker_peak_kib"], 42)
            self.assertEqual(report["processes"], [call])
            self.assertEqual(report["details"], "finished")

    def test_benchmark_ready_runs_both_workers_and_checks_recognition(self):
        from adapters.ocr.engines import worker
        from benchmarks.ocr import measure_pdf
        from engines.tesseract import probe

        with (
            patch.object(type(worker.ACTIVE), "check") as check,
            patch.object(probe, "page", return_value=b"%PDF-1.7"),
            patch.object(worker, "rasterize", return_value=object()) as render,
            patch.object(worker, "tesseract", return_value=[{"text": probe.EXPECTED}] * 2) as recognize,
        ):
            self.assertEqual(measure_pdf._ready()["words"], 2)
            render.assert_called_once()
            recognize.assert_called_once()
            check.assert_called_once()
            recognize.return_value = []
            with self.assertRaisesRegex(ValueError, "recognition"):
                measure_pdf._ready()
