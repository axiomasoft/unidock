"""Reconcile complete state on the admin path before any local release."""

import os
import struct
from datetime import UTC, datetime

from cryptography.fernet import Fernet, InvalidToken

from adapters.wire import encode, require, sha, strict


def durable(path, data, mode="xb"):
    with path.open(mode) as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Witness:
    """Independent head and immutable frames. Exclusive writer assumed by this rig."""

    def __init__(self, path, heads, space):
        self.path, self.heads, self.space = path, heads, space
        heads.mkdir()
        durable(path, b"")
        durable(heads / "0", b"0" * 64)

    @classmethod
    def attach(cls, path, heads, space):
        """Reopen with the current independent heads, never a restored pointer."""
        obj = cls.__new__(cls)
        obj.path, obj.heads, obj.space = path, heads, space
        obj.verify()
        return obj

    def verify(self, copy=None):
        data = (copy or self.path).read_bytes()
        last = "0" * 64
        result = []
        while data:
            require(len(data) >= 36, "short frame")
            n = struct.unpack(">I", data[:4])[0]
            raw = data[4 : n + 4]
            require(
                0 < n <= 1048576 and sha(raw) == data[n + 4 : n + 36].hex(),
                "journal digest",
            )
            row = strict(raw)
            require(
                row["space"] == self.space
                and row["prev_sha"] == last
                and row["seq"] == len(result) + 1
                and row["v"] == 1,
                "broken chain",
            )
            previous = result[-1]["writer_generation"] if result else 1
            require(
                row["writer_generation"]
                == row["epoch"]
                == previous + (row["kind"] == "writer"),
                "generation",
            )
            result.append(row)
            last = sha(raw)
            require((self.heads / str(len(result))).read_text() == last, "head")
            data = data[n + 36 :]
        require(len(result) + 1 == len(list(self.heads.iterdir())), "stale journal")
        return result

    def append(self, kind, key, payload, epoch=1):
        previous = self.verify()
        current = previous[-1]["writer_generation"] if previous else 1
        require(epoch == current + (kind == "writer"), "generation")
        n = len(previous) + 1
        raw = encode(
            {
                "v": 1,
                "space": self.space,
                "writer_generation": epoch,
                "seq": n,
                "epoch": epoch,
                "watermark": f"w{epoch}",
                "prev_sha": (self.heads / str(n - 1)).read_text(),
                "kind": kind,
                "key": key,
                "semantic_sha": sha(payload["scope"]),
                "payload_sha": sha(payload),
                "ts_utc": datetime.now(UTC).isoformat(),
                "proof": sha([key, payload]),
            }
        )
        durable(
            self.path, struct.pack(">I", len(raw)) + raw + bytes.fromhex(sha(raw)), "ab"
        )
        durable(self.heads / str(n), sha(raw).encode())
        self.verify()


def unavailable(reason, fn):
    try:
        fn()
    except (ValueError, FileNotFoundError, InvalidToken) as exc:
        if isinstance(exc, FileNotFoundError):
            require(reason in ("journal unavailable", "missing held version"), reason)
        elif isinstance(exc, InvalidToken):
            require(reason == "lost key", reason)
        else:
            require(str(exc) == reason, f"{reason}: {exc}")
        return reason
    raise AssertionError("unsafe success " + reason)


class Versions:
    def __init__(self, root):
        self.path = root
        root.mkdir()
        self.key = Fernet.generate_key()

    def put(self, version, raw):
        durable(self.path / version, Fernet(self.key).encrypt(raw))
        return {"version": version, "sha": sha(raw), "bytes": len(raw)}

    def verify(self, manifest, key, folder=None):
        path = folder or self.path
        for item in manifest:
            raw = Fernet(key).decrypt((path / item["version"]).read_bytes())
            require(
                sha(raw) == item["sha"] and len(raw) == item["bytes"], "wrong version"
            )
        require(
            {f.name for f in path.iterdir()} == {r["version"] for r in manifest},
            "orphan",
        )


class Effects:
    """Rebuild the freeze set from the independent log, never from a PG high ID."""

    def __init__(self, witness):
        self.witness = witness

    def arm(self, key, payload):
        for frame in self.witness.verify():
            if frame["kind"] == "call.armed":
                require(
                    frame["key"] != key
                    and frame["semantic_sha"] != sha(payload["scope"]),
                    "reconcile only",
                )
        self.witness.append("call.armed", key, payload)

    def frozen(self, receipts):
        pending = {}
        for f in self.witness.verify():
            if f["kind"] == "call.armed":
                item = receipts[f["key"]]
                require(f["payload_sha"] == sha(item), "reserve mismatch")
                pending[f["key"]] = item["reserve"]
        return pending
