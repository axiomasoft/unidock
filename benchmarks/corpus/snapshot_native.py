"""Deterministic native reader-worker -> reference-snapshot/1 synthesizer."""

from __future__ import annotations

from collections import defaultdict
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
_HEX64 = frozenset("0123456789abcdef")


def _rw_write(pipe: Any, obj: Mapping[str, Any]) -> None:
    raw = json.dumps(obj, separators=(",", ":"), sort_keys=True).encode("utf-8")
    pipe.write(struct.pack(">I", len(raw)) + raw)
    pipe.flush()


def _rw_read_raw(pipe: Any) -> tuple[bytes, dict[str, Any]] | None:
    hdr = pipe.read(4)
    if not hdr:
        return None
    if len(hdr) < 4:
        raise RuntimeError("reader_worker_truncated_frame_header")
    length = struct.unpack(">I", hdr)[0]
    if length == 0:
        raise RuntimeError("reader_worker_empty_frame")
    buf = bytearray()
    while len(buf) < length:
        chunk = pipe.read(length - len(buf))
        if not chunk:
            raise RuntimeError("reader_worker_truncated_frame")
        buf.extend(chunk)
    raw = bytes(buf)
    return raw, json.loads(raw.decode("utf-8"))


def _rw_read(pipe: Any) -> dict[str, Any] | None:
    item = _rw_read_raw(pipe)
    return None if item is None else item[1]


def _verify_block_payload(hdr: Mapping[str, Any], raw_body: bytes | None) -> None:
    if raw_body is None:
        raise RuntimeError("reader_worker_truncated_block_body")
    if "bytes" in hdr and len(raw_body) != int(hdr["bytes"]):
        raise RuntimeError(f"reader_worker_block_size_mismatch:{len(raw_body)}:{hdr['bytes']}")
    expected_sha = hdr.get("sha")
    if expected_sha is not None:
        actual_sha = hashlib.sha256(raw_body).hexdigest()
        if actual_sha != str(expected_sha):
            raise RuntimeError(f"reader_worker_block_sha_mismatch:{hdr.get('part')}:{hdr.get('n')}")


def _verify_inventory_end(parts: list[dict[str, Any]], end_msg: dict[str, Any] | None, stdout: Any) -> None:
    if end_msg is None or end_msg.get("op") != "End":
        raise RuntimeError("reader_worker_missing_end")
    end_count = end_msg.get("count")
    if not isinstance(end_count, int) or end_count != len(parts):
        raise RuntimeError(f"reader_worker_part_count_mismatch:{end_count}:{len(parts)}")
    proof = end_msg.get("proof")
    if not isinstance(proof, str) or len(proof) != 64 or not all(ch in _HEX64 for ch in proof):
        raise RuntimeError("reader_worker_invalid_end_proof")
    if _rw_read_raw(stdout) is not None:
        raise RuntimeError("reader_worker_trailing_frame_after_end")


def _drain_inventory(
    proc: Any,
    manifest: Mapping[str, Any],
    cmd: Mapping[str, Any],
    sha: str,
    spec: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None]:
    parts: list[dict[str, Any]] = []
    blocks: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    end_msg: dict[str, Any] | None = None
    next_n: dict[str, int] = defaultdict(int)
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
            part_name = str(msg["part"])
            block_n = int(msg["n"])
            if block_n != next_n[part_name]:
                raise RuntimeError(f"reader_worker_non_monotonic_block:{part_name}:{block_n}:{next_n[part_name]}")
            next_n[part_name] = block_n + 1
            body_pair = _rw_read_raw(proc.stdout)
            _verify_block_payload(msg, None if body_pair is None else body_pair[0])
            assert body_pair is not None
            blocks.append({"part": part_name, "n": block_n, "data": body_pair[1]})
            _rw_write(proc.stdin, {"ack": block_n, "part": part_name})
        elif mop == "Gap":
            gaps.append(msg)
        elif mop == "End":
            end_msg = msg
            break
    _verify_inventory_end(parts, end_msg, proc.stdout)
    return parts, blocks, gaps, end_msg


def _close_proc_pipes(proc: Any) -> None:
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                pass


def _wait_worker_clean(proc: Any, op: str, timeout_s: int) -> None:
    try:
        if proc.stdin:
            proc.stdin.close()
    except OSError:
        pass
    try:
        rc = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
        _close_proc_pipes(proc)
        raise RuntimeError(f"reader_worker_timeout:{op}") from None
    err_raw = b""
    if rc != 0:
        try:
            if proc.stderr:
                err_raw = proc.stderr.read(512)
        except OSError:
            pass
    _close_proc_pipes(proc)
    if rc != 0:
        excerpt = " ".join(err_raw.decode("utf-8", errors="replace").split())[:200]
        raise RuntimeError(f"reader_worker_exit_{rc}:{op}:{excerpt}")


def _run_worker_session(
    data: bytes,
    *,
    worker_bin: Path,
    manifest: Mapping[str, Any],
    spec: str,
    sha: str,
    op: str,
    timeout_s: int,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None]:
    nonce = hashlib.sha256(f"{op}:{sha}".encode("ascii")).hexdigest()[:32]
    proc = subprocess.Popen(  # noqa: S603 - isolated reader-worker binary with list argv
        [str(worker_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    session_err: BaseException | None = None
    probe_res: dict[str, Any] | None = None
    parts: list[dict[str, Any]] = []
    blocks: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    end_msg: dict[str, Any] | None = None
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
        assert proc.stdin is not None
        proc.stdin.write(data)
        proc.stdin.flush()

        if op == "probe":
            probe_res = _rw_read(proc.stdout)
            if probe_res is None or probe_res.get("op") != "probe_result":
                raise RuntimeError("reader_worker_missing_probe_result")
            if _rw_read_raw(proc.stdout) is not None:
                raise RuntimeError("reader_worker_trailing_frame_after_probe")
        else:
            parts, blocks, gaps, end_msg = _drain_inventory(proc, manifest, cmd, sha, spec)
    except BaseException as exc:
        session_err = exc
        proc.kill()
        raise
    finally:
        if session_err is not None:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            _close_proc_pipes(proc)
        else:
            _wait_worker_clean(proc, op, timeout_s)
    return probe_res, parts, blocks, gaps, end_msg


def read_native_document(
    data: bytes,
    *,
    worker_bin: Path = DEFAULT_WORKER_BIN,
    timeout_s: int = 60,
) -> dict[str, Any]:
    """Run isolated reader-worker probe + inventory over reader/1 with fail-closed framing checks."""
    if not worker_bin.is_file():
        raise FileNotFoundError(f"reader-worker binary not found: {worker_bin}")
    manifest = json.loads(subprocess.check_output([str(worker_bin), "describe"], timeout=15))  # noqa: S603
    spec = hashlib.sha256(
        json.dumps(manifest, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).hexdigest()
    sha = hashlib.sha256(data).hexdigest()

    probe_res, _, _, _, _ = _run_worker_session(
        data, worker_bin=worker_bin, manifest=manifest, spec=spec, sha=sha, op="probe", timeout_s=timeout_s
    )
    if not probe_res or probe_res.get("result") != "supported":
        return {
            "probe": probe_res or {"result": "error"},
            "parts": [],
            "blocks": [],
            "gaps": [],
            "end": None,
        }
    _, parts, blocks, gaps, end_msg = _run_worker_session(
        data, worker_bin=worker_bin, manifest=manifest, spec=spec, sha=sha, op="inventory", timeout_s=timeout_s
    )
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
            try:
                res = read_native_document(member_bytes, worker_bin=worker_bin)
            except RuntimeError as exc:
                anom_blocks.append(gap_block(f"zip:{origin_s}", "member_read_error", idx))
                discrepancies.append({"type": "zip_member_read_error", "origin": origin_s, "reason": str(exc)[:160]})
                continue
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
