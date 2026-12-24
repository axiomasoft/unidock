"""Single-owner offline experiment. Neither the host nor the double sees either log."""

from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
import fcntl
import hmac
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import time

from adapters.providers.attempt import Ledger, Profile, execute
from adapters.wire import encode, require, sha, strict


@dataclass(frozen=True)
class Approval:
    evidence: str
    epoch: int
    expires: int
    budget: int
    channel: str
    data: bool = False
    spend: bool = False


class Denied(Exception):
    """No new effect. A complete run needs a fresh read before disclosure."""


class Permit:
    def __init__(self, decision, grant, guard):
        self.guard = guard
        self.decision = decision
        self.grant = grant
        self.pin = secrets.token_bytes(32)
        self.live = False
        self.data, self.spend = grant.data, grant.spend
        self.epoch, self.budget = grant.epoch, grant.budget
        route = grant.channel
        self.profile = Profile(route, "integer-double", "synthetic", "1", True,
                               frozenset({"text"}), frozenset(), grant.expires,
                               max_bytes=1024, cap=2, synthetic=True)
        public = dict(route=route, model=self.profile.model, account=self.profile.account,
                      revision=self.profile.revision)
        self.scope = dict(evidence=grant.evidence, purpose="grid-review", budget=self.budget,
                          bundle=sha([public, decision.packet.instruction(), sha(b""), sha(b""), []]))

    @contextmanager
    def check(self, action):
        with self.guard(action, self.decision) as epoch:
            if (type(self.epoch) is not int or epoch != self.epoch
                    or self.grant.evidence != sha(self.decision.record())):
                raise Denied("scope")
            if self.data is not True or self.spend is not True:
                raise Denied("permission")
            if self.profile.route not in ("responses", "compatible"):
                raise Denied("channel")
            if type(self.grant.expires) is not int or time.time() >= self.grant.expires:
                raise Denied("expired")
            if type(self.budget) is not int or self.budget < 2:
                raise Denied("budget")
            yield

    @contextmanager
    def section(self, request):
        with self.check(request["action"]):
            token = dict(request=request, nonce=secrets.token_hex(16),
                         expires=min(time.time()+3, self.grant.expires))
            self.live = True
            try:
                yield token, hmac.digest(self.pin, encode(token), "sha256")
            finally:
                # The E08 executor checks this immediately after parsing the reply.
                self.live = time.time() < token["expires"]


class Peer:
    """Independent physical counter and invoice. Faults apply after receipt."""
    def __init__(self, journal, fault):
        self.journal, self.fault = journal, fault

    def call(self, key, body):
        raw = encode(body)
        self.journal.execute("INSERT INTO calls VALUES(?,?,?)", (key, sha(raw), len(raw)))
        result = subprocess.run([
            "bwrap", "--unshare-all", "--die-with-parent", "--new-session",
            "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "lib",
            "--symlink", "usr/lib64", "lib64", "--dev", "/dev", "--proc", "/proc",
            "--ro-bind", Path(__file__).with_name("double.py"), "/double.py",
            "/usr/bin/python3", "-IB", "/double.py",
        ], input=raw, capture_output=True, timeout=2, check=True, env={"PATH": "/usr/bin"})
        if self.fault == "lost":
            raise ConnectionError
        answer = strict(result.stdout)
        if self.fault == "context":
            answer["x"] = "0"
        if self.fault == "abstain":
            answer["t"] = None
        text = encode(answer).decode()
        receipt = dict(model=body["model"], revision="1", account="synthetic", physical=1,
                       usage=1, unit="USD-8", request_sha=sha(raw), image_sha=None)
        if "input" in body:
            receipt.update(status="completed", output=[dict(
                type="message", content=[dict(type="output_text", text=text)])])
        else:
            receipt.update(choices=[dict(finish_reason="stop", message=dict(content=text))])
        if self.fault == "model":
            receipt["model"] = "other"
        return encode(receipt)[:-1] if self.fault == "truncated" else encode(receipt)


@contextmanager
def trial(root, *, create=False):
    """Never recreate a missing journal on restart. Serialize both files as one owner."""
    if create:
        root.mkdir(mode=0o700)
    with ExitStack() as stack:
        lock = stack.enter_context((root/"owner").open("xb" if create else "rb"))
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not create:
            require(all((root/name).is_file() for name in ("ledger", "journal")), "reconcile")
        ledger = Ledger(root/"ledger")
        stack.callback(ledger.db.close)
        journal = sqlite3.connect(root/"journal", isolation_level=None)
        stack.callback(journal.close)
        session = Trial(ledger, journal)
        if create:
            journal.executescript("""
                CREATE TABLE effects(id,op,slot,proof UNIQUE,nonce UNIQUE,PRIMARY KEY(id,op,slot));
                CREATE TABLE calls(id PRIMARY KEY,request_sha,bytes);
                CREATE TABLE witness(digest);
            """)
            ledger.db.execute("CREATE TABLE decisions(id PRIMARY KEY,record,result)")
            journal.execute("INSERT INTO witness VALUES(?)", (session.digest(),))
        session.verify()
        yield session


class Trial:
    def __init__(self, ledger, journal):
        self.ledger, self.journal = ledger, journal
        self.db = ledger.db

    def digest(self):
        # Small synthetic series only. Any interrupted write requires reconciliation.
        return sha([list(conn.execute(f"SELECT * FROM {table} ORDER BY rowid"))
                    for conn, tables in ((self.db, ("decisions", "attempts", "observations", "steps")),
                                         (self.journal, ("effects", "calls"))) for table in tables])

    def verify(self):
        require(list(self.journal.execute("SELECT digest FROM witness")) == [(self.digest(),)],
                "reconcile")

    def _checkpoint(self):
        self.journal.execute("UPDATE witness SET digest=?", (self.digest(),))

    def used(self):
        return self.db.execute("SELECT coalesce(sum(coalesce(paid,cap)),0) FROM attempts").fetchone()[0]

    def process(self, decision, grant, guard, *, fault=None):
        """Persist a decision only. No proposal is returned from the dispatch path."""
        self.verify()
        key, record = decision.key, encode(decision.record()).decode()
        old = self.db.execute("SELECT record FROM decisions WHERE id=?", (key,)).fetchone()
        if old:
            require(old == (record,), "conflict")
            return
        if not decision.packet:
            result = dict(state="local" if decision.local is not None else "gap",
                          reason=decision.cause, value=decision.local)
        elif grant is None:
            result = dict(state="refused", reason="no_grant")
        else:
            permit = Permit(decision, grant, guard)
            try:
                with permit.check("reserve"):
                    if self.used() + permit.profile.cap > permit.budget:
                        raise Denied("budget")
                    permit.profile.prepare(decision.packet, ())
                answer = execute(permit.profile, decision.packet, key, self.ledger, self.journal,
                                 permit, permit.pin, Peer(self.journal, fault))
                if isinstance(answer, dict) and re.fullmatch(r"-?[0-9]{1,16}", answer["t"] or ""):
                    result = dict(state="proposal", value=answer["t"], reason=decision.cause)
                else:
                    reason = "abstain" if isinstance(answer, dict) else answer
                    result = dict(state="gap", reason=reason)
            except Denied as exc:
                self.ledger.close(key, "revoked", "blocked")
                result = dict(state="refused", reason=str(exc))
            result.update(channel=permit.profile.route, epoch=grant.epoch,
                          budget=grant.budget, expires=grant.expires)
        result.update(address=decision.evidence["observations"][decision.evidence["target"]]["address"],
                      basis=sha(decision.record()), confirmed=False)
        self.db.execute("INSERT INTO decisions VALUES(?,?,?)", (key, record, encode(result).decode()))
        self._checkpoint()

    def issue(self, decision, grant, guard):
        self.verify()
        record, raw = self.db.execute("SELECT record,result FROM decisions WHERE id=?",
                                      (decision.key,)).fetchone()
        require(strict(record) == decision.record(), "conflict")
        result = strict(raw)
        if result["state"] == "proposal":
            if (not grant or type(grant.budget) is not int or result["channel"] != grant.channel
                    or self.used() > grant.budget
                    or result["epoch"] != grant.epoch or time.time() >= result["expires"]):
                raise Denied("release")
            with Permit(decision, grant, guard).check("issue"):
                if time.time() >= result["expires"]:
                    raise Denied("expired")
                return result
        with guard("issue", decision):
            return result

    def audit(self, key):
        self.verify()
        row = self.db.execute(
            """SELECT a.transport,a.quality,a.unit,a.cap,a.paid,a.bill,a.response_sha,
                      o.verified,o.account,o.revision,o.usage
               FROM attempts a LEFT JOIN observations o USING(id) WHERE a.id=?""", (key,)
        ).fetchone()
        if not row:
            return None
        values = dict(zip(("transport", "quality", "unit", "cap", "paid", "bill", "response_sha",
                           "verified", "account", "revision", "usage"), row, strict=True))
        steps = self.db.execute("SELECT op,proof FROM steps WHERE id=? ORDER BY rowid", (key,)).fetchall()
        require(steps == self.journal.execute(
            "SELECT op,proof FROM effects WHERE id=? ORDER BY rowid", (key,)).fetchall(), "reconcile")
        return dict(**values, steps=steps)

    def settle(self, key):
        self.verify()
        bundle, = self.db.execute("SELECT bundle FROM attempts WHERE id=?", (key,)).fetchone()
        call = self.journal.execute("SELECT request_sha FROM calls WHERE id=?", (key,)).fetchone()
        require(call, "invoice")
        self.ledger.settle(key, bundle, dict(id=key, confirmed=True, unit="USD-8",
                                             bundle=bundle, request_sha=call[0], amount=1))
        self._checkpoint()
