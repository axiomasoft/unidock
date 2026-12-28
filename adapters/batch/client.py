"""Only the direct client's IPC volume is mounted. No input directory or evaluator."""

import hashlib
import json
import subprocess
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from adapters.wire import require as _require

from .inventory import LIMIT, content


def require(ok):
    _require(ok, "inconsistent pages")


def stop(row, stage, reason):
    row.update(
        stage=stage,
        reason=reason,
        state="refused"
        if stage in ("limit", "ingest")
        and reason in ("Limit", "unsupported", "requires_expansion", "ambiguous", "encrypted", "Corrupt", "Denied")
        else "unavailable",
    )
    return row


def consume(stream, row, destination):
    header = json.loads(stream.readline())
    if "error" in header:
        return stop(row, header["stage"], header["error"])
    receipt = header["receipt"]
    require(receipt["state"] == "accepted")
    row.update(receipt=receipt, replay=header["replay"])
    parts: list[dict[str, Any]] = []
    meta, previous = None, None
    count = pages = 0
    digest = hashlib.sha256()
    segment = None
    for line in stream:
        page = json.loads(line)
        if "error" in page:
            return stop(row, page["stage"], page["error"])
        require(page["state"] == "page" and page["rev"] == receipt["rev"])
        current = {k: page[k] for k in ("space", "snap", "reader", "inventory", "reason", "expected")}
        if meta is None:
            meta = current
        require(meta == current)
        part = page["part"]
        ordinal = part["ordinal"]
        require(ordinal == (previous["ordinal"] if previous else 0))
        block = previous["block"] if previous else 0
        start = previous["index"] if previous else 0
        require(0 <= block < max(1, part["blocks"]))
        require(bool(page["items"]) == bool(part["blocks"]))
        if ordinal == len(parts):
            parts.append(part)
        require(parts[-1] == part)
        for item in page["items"]:
            addr, value = item["address"], item["value"]
            require(addr["part"] == part["id"] and all(addr[k] == page[k] for k in ("space", "rev", "snap")))
            selector = addr["selector"]
            require(selector["path"][0] == str(value["row"]))
            if selector["kind"] == "segment":
                require(selector["path"] == [str(value["row"]), str(value["segment"])])
                if segment is None:
                    segment = (addr["part"], value["record"], hashlib.sha256(), 0, 0)
                pid, record, h, offset, index = segment
                data = value["fragment"].encode()
                require(
                    (pid, record, index) == (part["id"], value["record"], value["segment"])
                    and value["range"] == [offset, offset + len(data)]
                )
                h.update(data)
                segment = (pid, record, h, offset + len(data), index + 1)
                if value["last"]:
                    require(h.hexdigest() == record)
                    segment = None
            else:
                require(segment is None and selector["kind"] == "record")
            count += 1
        pages += 1
        digest.update(line)
        after = page["next"]
        if after is None:
            require(not stream.read(1) and segment is None and block + 1 >= part["blocks"])
            break
        # A page may end inside the block. Otherwise the next cursor must
        # address the immediate successor, including empty parts.
        successor = (ordinal, block + 1, 0) if block + 1 < part["blocks"] else (ordinal + 1, 0, 0)
        allowed = [successor]
        if len(page["items"]) == 128:
            allowed.append((ordinal, block, start + 128))
        require(after["snap"] == page["snap"] and (after["ordinal"], after["block"], after["index"]) in allowed)
        previous = after
    else:
        raise ValueError("truncated")
    complete = meta["inventory"] == "complete"
    require(meta["expected"] == (len(parts) if complete else None))
    counts = Counter(p["state"] for p in parts)
    # Publish only after the last authorized page. Keep the original host.read pages.
    stream.seek(0)
    stream.readline()
    with destination.open("xb") as out:
        while chunk := stream.read(1 << 20):
            out.write(chunk)
    row.update(
        meta,
        parts=parts,
        known=len(parts),
        counts={s: counts[s] for s in row["counts"]},
        format=parts[0]["format"] or row["signature"],
        pages=pages,
        items=count,
        details=destination.name,
        pages_sha256=digest.hexdigest(),
        stage="read",
        state="stored" if complete and counts["stored"] == len(parts) else "partial",
    )
    return row


def process(fd, entry, command, out):
    row: dict[str, Any] = dict(
        entry,
        stage=None,
        state=None,
        reason=None,
        expected=None,
        known=0,
        counts=dict(stored=0, empty=0, gap=0),
        receipt=None,
        replay=False,
        parts=[],
        format=entry["signature"],
        method="D18/host-read/1",
        analysis="disabled",
    )
    if entry["inventory_error"]:
        return stop(row, "inventory", entry["inventory_error"])
    if entry["bytes"] > LIMIT:
        return stop(row, "limit", "Limit")
    try:
        size, sha, raw = content(fd, Path(entry["path"]).parts)
    except OSError:
        return stop(row, "inventory", "inaccessible_or_changed")
    if (size, sha) != (entry["bytes"], entry["sha"]):
        return stop(row, "inventory", "changed")
    with tempfile.TemporaryFile(dir=out) as stream:
        try:
            result = subprocess.run(  # noqa: S603
                [*command, "batch-one", entry["id"]], input=raw, stdout=stream, stderr=subprocess.PIPE, timeout=900
            )
        except subprocess.TimeoutExpired:
            return stop(row, "transport", "timeout")
        stream.seek(0)
        if result.returncode:
            error = result.stderr.strip()
            try:
                header = json.loads(stream.readline())
                if header["receipt"]["state"] == "accepted":
                    row.update(receipt=header["receipt"], replay=header["replay"])
            except (KeyError, ValueError, TypeError):
                pass  # No complete receipt before the transport failed.
            return stop(row, "transport", "Denied" if error == b"Error: Denied" else "client_error")
        try:
            return consume(stream, row, out / (entry["id"] + ".jsonl"))
        except (KeyError, ValueError, TypeError, IndexError):
            return stop(row, "read", "invalid_pages")
