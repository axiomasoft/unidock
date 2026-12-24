"""Operator side of the offline trial. The policy ledger lives outside restored data."""

from contextlib import contextmanager, closing
from io import BytesIO
import sqlite3
import subprocess
import time

from PIL import Image

from adapters.wire import encode, require, sha, strict
from tools.learning.store import publish
from experiments.ocr.method import LIMITS, bundle_files, method, recognize, stage, target


def plan(binding, source, png, regions, names, expires):
    require(binding in ("host", "local"), "binding")
    require(names, "version_unavailable")
    require(len(names) == 1, "profile_conflict")
    spec = method(names[0])
    require(source["png"] == sha(png), "image_changed")
    require(0 < len(regions) <= LIMITS["regions"], "region_limit")
    with Image.open(BytesIO(png)) as page:
        require(page.format == "PNG" and page.mode == "RGB" and page.size == (580, 760), "format")
        targets = [target(page, source["cell"], rect) for rect in regions]
    require(len(set(map(sha, targets))) == len(targets), "duplicate_region")
    return dict(binding=binding, source=source, targets=targets, layers=["png"], method=spec,
                profile_sha=sha(spec), expires=expires, route="explicit_regions", training=False)


class Trial:
    def __init__(self, ledger, cache, access, *, create=False):
        self.ledger, self.cache, self.access = ledger, cache, access
        if create:
            cache.mkdir()
            ledger.touch(exist_ok=False)
            with closing(sqlite3.connect(ledger)) as db:
                db.executescript("""
                    CREATE TABLE policy(epoch INTEGER PRIMARY KEY, binding TEXT, grant_sha TEXT);
                    CREATE TABLE revoked(profile TEXT PRIMARY KEY);
                    CREATE TABLE jobs(id TEXT PRIMARY KEY, result_sha TEXT);
                    CREATE TABLE gaps(id TEXT, phase TEXT, reason TEXT, PRIMARY KEY(id, phase, reason));
                """)

    @contextmanager
    def transaction(self):
        require(self.ledger.is_file() and not self.ledger.is_symlink(), "policy_unavailable")
        with closing(sqlite3.connect(self.ledger)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def validate(db, grant):
        require(type(grant["expires"]) is int and time.time() < grant["expires"], "expired")
        spec = grant["method"]
        require(grant["profile_sha"] == sha(spec), "profile_changed")
        require(not db.execute("SELECT 1 FROM revoked WHERE profile=?",
                               (grant["profile_sha"],)).fetchone(), "profile_revoked")
        require(grant["layers"] == ["png"] and grant["training"] is False, "scope")

    def activate(self, binding, source, png, regions, names, expires):
        # Only the trial supervisor has this port. Job inputs never select a method.
        try:
            grant = plan(binding, source, png, regions, names, expires)
            with self.transaction() as db:
                self.validate(db, grant)
                bundle_files(grant["method"])
                epoch = db.execute("INSERT INTO policy(binding,grant_sha) VALUES(?,?)",
                                   (binding, sha(grant))).lastrowid
            return dict(epoch=epoch, grant=grant)
        except (ValueError, OSError, sqlite3.Error) as error:
            basis = sha([binding, source, regions, names, expires])
            return self.gap(basis, "activate", error)

    def gap(self, key, phase, error):
        reason = str(error) if isinstance(error, ValueError) else "storage_unavailable"
        try:
            with self.transaction() as db:
                db.execute("INSERT OR IGNORE INTO gaps VALUES(?,?,?)", (key, phase, reason))
        except (ValueError, OSError, sqlite3.Error):
            reason = "policy_unavailable"
        return dict(state="gap", reason=reason)

    def revoke(self, job):
        with self.transaction() as db:
            db.execute("INSERT OR IGNORE INTO revoked VALUES(?)", (job["grant"]["profile_sha"],))

    @contextmanager
    def section(self, job):
        grant = job["grant"]
        def current(db):
            self.validate(db, grant)
            active = db.execute("SELECT epoch,grant_sha FROM policy WHERE binding=? ORDER BY epoch DESC LIMIT 1",
                                (grant["binding"],)).fetchone()
            require(active == (job["epoch"], sha(grant)), "stale_grant")

        # Authenticate the whole job before using its path. Keep the D18 barrier
        # through commit and recheck policy after acquiring both locks.
        with self.transaction() as db:
            current(db)
        with self.access(grant["binding"], grant["source"]) as png:
            with self.transaction() as db:
                current(db)
                require(sha(png) == grant["source"]["png"], "image_changed")
                yield db, png
                self.validate(db, grant)

    def read(self, db, key):
        row = db.execute("SELECT result_sha FROM jobs WHERE id=?", (key,)).fetchone()
        if row is None:
            return None
        file = self.cache / row[0] / "result.json"
        require(file.is_file() and not file.is_symlink(), "result_unavailable")
        raw = file.read_bytes()
        require(sha(raw) == row[0], "result_changed")
        result = strict(raw)
        require(result["job"] == key, "wrong_job")
        return result

    def execute(self, job, after_crop=None):
        key, grant = sha(job), job["grant"]
        spec = grant["method"]
        rows = []
        for region in grant["targets"]:
            with self.section(job) as (db, png):
                if not rows and self.read(db, key) is not None:
                    bundle_files(spec)
                    return
                with stage(spec) as folder, Image.open(BytesIO(png)) as page:
                    rows.append(recognize(page, region, spec, folder))
            # Deliberately outside both locks. A revoke must win before the next
            # crop or final commit, even when the last worker already returned.
            if after_crop:
                after_crop(len(rows))
        with self.section(job) as (db, _):
            bundle_files(spec)
            raw = encode(dict(job=key, rows=rows))
            if self.read(db, key) is None:
                publish(self.cache, sha(raw), {"result.json": raw})
                db.execute("INSERT INTO jobs VALUES(?,?)", (key, sha(raw)))

    def request(self, job, *, run=False, after_crop=None):
        key = sha(job)
        phase = "work" if run else "issue"
        try:
            require(set(job) in ({"grant", "epoch"}, {"grant", "epoch", "repeat"})
                    and type(job["epoch"]) is int and job.get("repeat", 1) == 1, "bad_job")
            if run:
                self.execute(job, after_crop)
                return dict(state="stored", job=key)
            with self.section(job) as (db, _):
                bundle_files(job["grant"]["method"])
                result = self.read(db, key)
                require(result is not None, "unfinished")
                return dict(state="review", **result)
        except (ValueError, OSError, sqlite3.Error) as error:
            return self.gap(key, phase, error)
        except subprocess.SubprocessError:
            return self.gap(key, phase, ValueError("authority_unavailable"))
