"""Deterministic native reader-worker -> reference-snapshot/1 synthesizer."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
from pathlib import Path
import struct
import subprocess
from typing import Any

from benchmarks.corpus.core import ROOT
from benchmarks.corpus.run import expand as expand_zip
from benchmarks.corpus.snapshot_native_builders import (
    _DOC_A4_H_MPT,
    _DOC_A4_W_MPT,
    gap_block,
    native_result_to_pages,
)
from tools.eval.silver_to_gold import audit_table_decimals
from tools.eval.snapshots import validate_snapshot

DEFAULT_WORKER_BIN = ROOT / "target/debug/reader-worker"


def _rw_write(pipe: Any, obj: Mapping[str, Any]) -> None:
    raw = json.dumps(obj, separators=(",", ":"), sort_keys=True).encode("utf-8")
    pipe.write(struct.pack(">I", len(raw)) + raw)
    pipe.flush()


def _rw_read(pipe: Any) -> dict[str, Any] | None:
    hdr = pipe.read(4)
    if len(hdr) < 4:
        return None
    length = struct.unpack(">I", hdr)[0]
    buf = bytearray()
    while len(buf) < length:
        chunk = pipe.read(length - len(buf))
        if not chunk:
            raise RuntimeError("reader_worker_truncated_frame")
        buf.extend(chunk)
    return json.loads(buf.decode("utf-8"))


def read_native_document(
    data: bytes,
    *,
    worker_bin: Path = DEFAULT_WORKER_BIN,
    timeout_s: int = 60,
) -> dict[str, Any]:
    """Run isolated reader-worker probe + inventory over the reader/1 wire protocol."""
    if not worker_bin.is_file():
        raise FileNotFoundError(f"reader-worker binary not found: {worker_bin}")
    manifest = json.loads(subprocess.check_output([str(worker_bin), "describe"], timeout=15))
    spec = hashlib.sha256(
        json.dumps(manifest, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).hexdigest()
    sha = hashlib.sha256(data).hexdigest()

    def _run_session(op: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None]:
        nonce = hashlib.sha256(f"{op}:{sha}".encode("ascii")).hexdigest()[:32]
        proc = subprocess.Popen(
            [str(worker_bin)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            hello = {"manifest": manifest, "nonce": nonce, "op": "hello", "spec": spec}
            _rw_write(proc.stdin, hello)
            if _rw_read(proc.stdout) != hello:
                raise RuntimeError("reader_worker_hello_mismatch")
            cmd: dict[str, Any] = {
                "bytes": len(data),
                "input_sha": sha,
                "limits": manifest["limits"],
                "nonce": nonce,
                "op": op,
                "protocol": "reader/1",
                "spec": spec,
            }
            if op == "inventory":
                cmd["snap"] = hashlib.sha256(f"snap:{sha}".encode("ascii")).hexdigest()[:32]
            _rw_write(proc.stdin, cmd)
            proc.stdin.write(data)
            proc.stdin.flush()

            if op == "probe":
                return _rw_read(proc.stdout), [], [], [], None

            parts: list[dict[str, Any]] = []
            blocks: list[dict[str, Any]] = []
            gaps: list[dict[str, Any]] = []
            end_msg: dict[str, Any] | None = None
            fence = 1
            while True:
                msg = _rw_read(proc.stdout)
                if msg is None:
                    break
                mop = msg.get("op")
                if mop == "Checkpoint":
                    _rw_write(proc.stdin, {"resume": msg["layer"]})
                elif mop == "Part":
                    parts.append(msg)
                    _rw_write(
                        proc.stdin,
                        {
                            "fence": fence,
                            "input_sha": sha,
                            "limits": manifest["limits"],
                            "op": "Begin",
                            "part": msg["part"],
                            "snap": cmd["snap"],
                            "spec": spec,
                            "version": 1,
                        },
                    )
                    fence += 1
                elif mop == "Block":
                    body = _rw_read(proc.stdout)
                    if body is not None:
                        blocks.append({"part": msg["part"], "n": msg["n"], "data": body})
                    _rw_write(proc.stdin, {"ack": msg["n"], "part": msg["part"]})
                elif mop == "Gap":
                    gaps.append(msg)
                elif mop == "End":
                    end_msg = msg
                    break
            return None, parts, blocks, gaps, end_msg
        finally:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

    probe_res, _, _, _, _ = _run_session("probe")
    if not probe_res or probe_res.get("result") != "supported":
        return {
            "probe": probe_res or {"result": "error"},
            "parts": [],
            "blocks": [],
            "gaps": [],
            "end": None,
        }
    _, parts, blocks, gaps, end_msg = _run_session("inventory")
    return {
        "probe": probe_res,
        "parts": parts,
        "blocks": blocks,
        "gaps": gaps,
        "end": end_msg,
    }


def _synthesize_zip(
    data: bytes,
    *,
    worker_bin: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    staged: dict[tuple[int, ...], bytes] = {}
    manifest = expand_zip(data, set(), staged)
    discrepancies: list[dict[str, Any]] = []
    pages: list[dict[str, Any]] = []
    entries = manifest.get("entries") or []

    anom_blocks: list[dict[str, Any]] = []
    if manifest.get("state") not in (None, "ok", "read", "nested"):
        st = str(manifest.get("state"))
        anom_blocks.append(gap_block("zip", st, 1))
        discrepancies.append({"type": "archive_state", "reason": st})

    for idx, entry in enumerate(entries, 1):
        origin = tuple(entry.get("origin") or ())
        st = str(entry.get("state") or "")
        origin_s = "/".join(str(x) for x in origin)
        if st == "read" and origin in staged:
            member_bytes = staged[origin]
            res = read_native_document(member_bytes, worker_bin=worker_bin)
            det_fmt = str((res.get("probe") or {}).get("format") or "bin")
            if (res.get("probe") or {}).get("result") == "supported":
                m_pages, m_disc = native_result_to_pages(det_fmt, res, prefix=f"zip:{origin_s}/")
                for mp in m_pages:
                    mp["page"] = len(pages) + 1
                    pages.append(mp)
                discrepancies.extend(m_disc)
            else:
                anom_blocks.append(gap_block(f"zip:{origin_s}", f"member_unsupported:{det_fmt}", idx))
                discrepancies.append({"type": "zip_member_unsupported", "origin": origin_s, "format": det_fmt})
        elif st not in ("directory", "nested"):
            anom_blocks.append(gap_block(f"zip:{origin_s}", st, idx))
            discrepancies.append({"type": "zip_entry_anomaly", "origin": origin_s, "reason": st})

    if anom_blocks or not pages:
        pages.insert(
            0,
            {
                "page": 1,
                "width_mpt": _DOC_A4_W_MPT,
                "height_mpt": _DOC_A4_H_MPT,
                "rotation": 0,
                "blocks": anom_blocks or [gap_block("zip", str(manifest.get("state") or "empty"), 1)],
            },
        )
        for i, pg in enumerate(pages, 1):
            pg["page"] = i
    return pages, discrepancies


def synthesize_native_snapshot(
    doc_meta: Mapping[str, Any],
    source_path: Path,
    *,
    worker_bin: Path = DEFAULT_WORKER_BIN,
    native_result: Mapping[str, Any] | None = None,
    generator: str = "reader-worker/1",
) -> dict[str, Any]:
    """Synthesize a schema-valid reference-snapshot/1 for any non-visual corpus doc."""
    code = str(doc_meta["code"])
    fmt = str(doc_meta["format"]).lower()
    data = source_path.read_bytes()
    actual_sha = hashlib.sha256(data).hexdigest()
    expected_sha = str(doc_meta["sha"])
    if actual_sha != expected_sha:
        raise ValueError(f"source_sha_mismatch:{code}")

    if fmt == "zip":
        pages, discrepancies = _synthesize_zip(data, worker_bin=worker_bin)
        det_fmt = "zip"
    else:
        res = dict(native_result) if native_result is not None else read_native_document(data, worker_bin=worker_bin)
        det_fmt = str((res.get("probe") or {}).get("format") or fmt)
        pages, discrepancies = native_result_to_pages(det_fmt, res)

    dec_issues = audit_table_decimals(pages)
    if dec_issues:
        discrepancies.extend(dec_issues)

    # Machine-generated snapshots are ALWAYS silver until explicitly approved by a human reviewer.
    return validate_snapshot(
        {
            "schema": "reference-snapshot/1",
            "snapshot_id": code,
            "source_sha": expected_sha,
            "family_id": str(doc_meta["family"]),
            "cohort": "validation",
            "status": "silver",
            "provenance": {
                "generator": generator,
                "model": det_fmt,
                "reviewer": None,
                "human_verified": False,
                "auto_audit": "clean" if not discrepancies else "has_discrepancies",
                "discrepancies": discrepancies,
            },
            "pages": pages,
        }
    )
