"""E08 executor, simulation only. The physical journal survives coordinator rollback."""

import hmac
import sqlite3
import time
from dataclasses import dataclass

from .protocol import CHANNELS, Hub, encode, require, sha, strict


@dataclass(frozen=True)
class Profile:
    route: str
    model: str
    account: str
    revision: str
    isolation: bool
    layers: frozenset
    checked: frozenset
    expires: int
    max_bytes: int = 1 << 20
    cap: int = 500
    synthetic: bool = False

    @property
    def unit(self):
        return "launch" if self.route in {"agy", "codex"} else "USD-8"

    def prepare(self, packet, uploads):
        adapter = CHANNELS[self.route]
        require(
            self.synthetic and self.isolation and self.expires > time.time(), "closed"
        )
        required = {"text"} | ({"pixels"} if packet.png else set())
        if packet.pdf or uploads and not isinstance(adapter, Hub):
            required.update({"whole", "hidden", "attachments", "inventory"})
        require(required <= self.layers, "modality")
        if isinstance(adapter, Hub):
            require(not packet.png or uploads == (packet.png,), "image binding")
            require(self.account == "synthetic", "account")
            require(Hub.checks <= self.checked and self.cap // 100 > 0, "hub closed")
        require(
            not uploads or self.route in ("responses", "hub-agy", "hub-codex"),
            "uploads",
        )
        require(
            len(uploads) <= 2
            and all(uploads)
            and len({sha(f) for f in uploads}) == len(uploads),
            "attachments",
        )
        require(not packet.pdf or not uploads, "ambiguous PDF")
        body = adapter.prepare(self.model, packet, [sha(f) for f in uploads])
        require(
            len(encode(body)) + len(packet.png) + sum(map(len, uploads))
            <= self.max_bytes,
            "bytes",
        )
        return adapter


class Ledger:
    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS attempts (
          id TEXT PRIMARY KEY, bundle TEXT, unit TEXT, cap INTEGER, transport TEXT,
          quality TEXT DEFAULT 'pending', paid INTEGER, bill TEXT, response_sha TEXT,
          CHECK(paid IS NULL OR paid BETWEEN 0 AND cap));
        CREATE TABLE IF NOT EXISTS observations (
          id TEXT PRIMARY KEY, requested TEXT NOT NULL, reported TEXT, verified TEXT,
          account TEXT, revision TEXT, image_sha TEXT, usage INTEGER, unit TEXT);
        CREATE TABLE IF NOT EXISTS steps (
          id TEXT, op TEXT, slot INTEGER, proof TEXT UNIQUE, nonce TEXT UNIQUE,
          PRIMARY KEY(id,op,slot));
        CREATE TABLE IF NOT EXISTS cleanup (
          id TEXT, slot INTEGER, name TEXT UNIQUE, file_id TEXT, deleted INTEGER DEFAULT 0,
          PRIMARY KEY(id,slot));
        """)

    def reserve(self, key, bundle, unit, cap, budget):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            used = self.db.execute(
                "SELECT coalesce(sum(coalesce(paid,cap)),0) FROM attempts WHERE unit=?",
                (unit,),
            ).fetchone()[0]
            require(type(cap) is int and 0 < cap <= budget - used, "budget")
            self.db.execute(
                "INSERT INTO attempts(id,bundle,unit,cap,transport) VALUES(?,?,?,?,'reserved')",
                (key, bundle, unit, cap),
            )
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def arm(self, key, op, slot, token):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            expected = "reserved" if op == "arm" else "armed"
            require(
                self.db.execute(
                    "UPDATE attempts SET transport='armed' WHERE id=? AND transport=?",
                    (key, expected),
                ).rowcount
                == 1,
                "reconcile",
            )
            self.db.execute(
                "INSERT INTO steps VALUES(?,?,?,?,?)",
                (key, op, slot, sha(token), token["nonce"]),
            )
            if op == "upload.armed":
                self.db.execute(
                    "INSERT INTO cleanup(id,slot,name) VALUES(?,?,?)",
                    (key, slot, sha([key, slot])),
                )
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def observe(self, key, profile, receipt, request, packet):
        require(isinstance(receipt, dict), "receipt")
        valid = (
            receipt.get("model") == profile.model
            and receipt.get("account") == profile.account
            and (
                receipt.get("revision") == profile.revision
                and type(receipt.get("physical")) is int
                and receipt["physical"] == 1
                and receipt.get("request_sha") == sha(request)
            )
        )
        usage = receipt.get("usage")
        if (
            type(usage) is not int
            or usage < 0
            or usage > 2**63 - 1
            or receipt.get("unit") != profile.unit
        ):
            usage = None

        def string(k):
            value = receipt.get(k)
            return value if type(value) is str else None

        self.db.execute(
            "INSERT INTO observations VALUES(?,?,?,?,?,?,?,?,?)",
            (
                key,
                profile.model,
                string("model"),
                profile.model if valid else None,
                string("account"),
                string("revision"),
                string("image_sha"),
                usage,
                string("unit"),
            ),
        )
        require(valid, "unverified_identity")
        require(
            usage is not None
            and usage <= (1 if profile.unit == "launch" else profile.cap),
            "usage",
        )
        require(
            receipt["image_sha"] == (sha(packet.png) if packet.png else None), "layer"
        )

    def settle(self, key, bundle, invoice):
        require(
            invoice["confirmed"] is True
            and type(invoice["amount"]) is int
            and invoice["id"] == key
            and invoice["bundle"] == bundle,
            "bill",
        )
        require(
            self.db.execute(
                """UPDATE attempts SET paid=?,bill=? WHERE id=? AND bundle=?
             AND unit=? AND transport IN ('received','unknown','cancelled','timeout','revoked')
             AND (bill IS NULL OR bill=?)""",
                (
                    invoice["amount"],
                    sha(invoice),
                    key,
                    bundle,
                    invoice["unit"],
                    sha(invoice),
                ),
            ).rowcount
            == 1,
            "conflict",
        )

    def close(self, key, state, quality, raw=None):
        self.db.execute(
            "UPDATE attempts SET transport=?,quality=?,response_sha=? WHERE id=?",
            (state, quality, sha(raw) if raw is not None else None, key),
        )


def _build_attempt_bundle(profile, packet, uploads):
    public = dict(
        route=profile.route,
        account=profile.account,
        revision=profile.revision,
        model=profile.model,
    )
    bundle = sha(
        [
            public,
            packet.instruction(),
            sha(packet.png),
            sha(packet.pdf),
            list(map(sha, uploads)),
        ]
    )
    return public, bundle


def _run_armed_step(key, public, ledger, journal, authority, pinned, op, slot, send):
    request = dict(
        authority.scope,
        id=key,
        action=op,
        slot=slot,
        route=public,
        epoch=authority.epoch,
    )
    with authority.section(request) as (token, signature):
        require(
            hmac.compare_digest(signature, hmac.digest(pinned, encode(token), "sha256"))
            and token["request"] == request
            and token["nonce"],
            "signature",
        )
        ledger.arm(key, op, slot, token)
        # Autocommit on the independent journal before a possible physical effect.
        journal.execute(
            "INSERT INTO effects VALUES(?,?,?,?,?)",
            (key, op, slot, sha(token), token["nonce"]),
        )
        require(
            authority.live
            and authority.data
            and authority.spend
            and authority.epoch == request["epoch"]
            and 0 < token["expires"] - time.time() <= 5,
            "grant",
        )
        return send()


def execute(profile, packet, key, ledger, journal, authority, pinned, peer, uploads=()):
    """No retry/fallback. Only a separate reconciliation can settle an unknown."""
    adapter = profile.prepare(packet, uploads)
    public, bundle = _build_attempt_bundle(profile, packet, uploads)
    require(authority.data and authority.spend and authority.scope["bundle"] == bundle, "approval")
    require(not journal.execute("SELECT 1 FROM effects WHERE id=?", (key,)).fetchone(), "reconcile")
    cap = 1 if profile.unit == "launch" else profile.cap
    if isinstance(adapter, Hub):
        cap = cap // 100 * 100
    ledger.reserve(key, bundle, profile.unit, cap, authority.budget)

    def step(op, slot, send):
        return _run_armed_step(key, public, ledger, journal, authority, pinned, op, slot, send)

    files = []
    raw = None
    try:
        step("arm", 0, lambda: None)
        for i, data in enumerate(uploads):
            ack = step("upload.armed", i, lambda: peer.upload(sha([key, i]), data))
            require(ack["sha"] == sha(data), "upload")
            files.append(ack["id"])
            ledger.db.execute("UPDATE cleanup SET file_id=? WHERE id=? AND slot=?", (ack["id"], key, i))
        request = adapter.prepare(profile.model, packet, files)
        raw = step("call.armed", 0, lambda: peer.call(key, request))
        receipt = strict(raw)
        ledger.observe(key, profile, receipt, request, packet)
        answer = packet.validate(adapter.parse(receipt))
        require(authority.live and authority.data, "revoked")
    except (TimeoutError, ConnectionError, InterruptedError) as e:
        state = {TimeoutError: "timeout", InterruptedError: "cancelled"}.get(type(e), "unknown")
        ledger.close(key, state, "blocked")
        return state
    except (ValueError, TypeError, KeyError, IndexError) as e:
        state = "revoked" if str(e) == "revoked" else ("received" if raw else "unknown")
        ledger.close(key, state, "invalid", raw)
        return "invalid"
    except BaseException:
        ledger.close(key, "unknown", "blocked")
        raise
    finally:
        for i, f in enumerate(files):
            if peer.delete(f) == f:
                ledger.db.execute("UPDATE cleanup SET deleted=1 WHERE id=? AND slot=?", (key, i))
    ledger.close(key, "received", "candidate", raw)
    return answer
