#!/usr/bin/env python3
"""Live E14 rehearsal on disposable Docker Compose projects.

Covers:
  - Default keep (D13) blocks arm_retirement
  - E06 fail-closed when PDP (policy) is stopped
  - Multi-owner original holds (keep_source / wrong actor rejected / partial release blocks)
  - release_vote withdrawal via expire_hold trigger
  - arm_retirement (idempotent replay) + physical unlink + finish_retirement
  - Cold backup (ops.volumes.save) and restore (ops.volumes.restore) to a fresh project
  - Shredded/retired original does not reappear; held document reads cleanly
  - Full DR checklist via ops.dr_check.run_dr_check
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import time
from pathlib import Path

from benchmarks.corpus.fixture import fixture
from ops.dr_check import run_dr_check
from ops.scratch import Scratch
from ops.volumes import ROOT, fresh, restore, save, utility


def _run(project: str, *args: str, fail: bool = False) -> str:
    cmd = ["docker", "compose", "-p", project, "-f", str(ROOT / "deploy/compose.yaml"), *args]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)  # noqa: S603
    if bool(p.returncode) != fail:
        raise RuntimeError(f"{project} {args} unexpected rc={p.returncode}\nstdout={p.stdout}\nstderr={p.stderr}")
    return p.stdout.strip() or p.stderr.strip()


def _app(project: str, *args: str, fail: bool = False) -> str:
    return _run(project, "exec", "-T", "app", "/unidock", *args, fail=fail)


def _sql(project: str, stmt: str, *, user: str = "postgres", fail: bool = False) -> str:
    return _run(
        project,
        "exec",
        "-T",
        "db",
        "psql",
        "-XAtq",
        "-v",
        "ON_ERROR_STOP=1",
        "-h",
        "/var/run/postgresql",
        "-U",
        user,
        "-d",
        "fs",
        "-c",
        "SET search_path=fs,pg_catalog; " + stmt,
        fail=fail,
    )


def _send(project: str, op: str, file_name: str, key: str, *, fail: bool = False) -> dict | str:
    out = _run(project, "run", "--rm", "--no-deps", "client", op, "/input/" + file_name, key, fail=fail)
    return json.loads(out) if out.startswith("{") else out


def _wait_sealed(project: str, rev: str) -> dict:
    last: dict = {}
    for _ in range(240):
        last = json.loads(_app(project, "snapshot", rev))
        if last["state"] == "sealed":
            return last
        time.sleep(0.1)
    raise RuntimeError(f"snapshot {rev} stuck in state={last.get('state')}")


def main() -> None:
    if not __debug__:
        raise RuntimeError("run without -O")
    os.chdir(ROOT)
    project = "fse14" + secrets.token_hex(4)
    clone = project + "copy"
    for name in (project, clone):
        fresh(name)

    env_backup = os.environ.copy()
    for name in ("FS_LOCAL", "FS_HOST", "FS_CLIENT_USER", "FS_SENDER_USER", "FS_RUNTIME"):
        os.environ.pop(name, None)
    os.environ["FS_PROJECT"] = project
    os.environ["FS_ALLOWED_PATHS"] = json.dumps(
        json.loads((ROOT / "deploy/demo-paths.json").read_text(encoding="utf-8"))
    )

    try:
        with Scratch() as tmp:
            root = Path(tmp)
            input_dir = root / "input"
            input_dir.mkdir(mode=0o755)
            fixture(input_dir)
            xml_path = input_dir / "retire.xml"
            xml_path.write_bytes(b'<?xml version="1.0" encoding="UTF-8"?><doc><item id="1">e14</item></doc>')
            xml_path.chmod(0o444)
            os.environ["FS_INPUT"] = str(input_dir)

            _run(project, "up", "-d", "--wait", "--wait-timeout", "60")

            # 1. Ingest held.xlsx (MIX-XLSX-001) and retire.xml.
            held_rec = _send(project, "send", "book.xlsx", "held-k1")["data"]
            retire_rec = _send(project, "send", "retire.xml", "retire-k1")["data"]
            _wait_sealed(project, held_rec["rev"])
            retire_snap = _wait_sealed(project, retire_rec["rev"])
            held_addr = json.loads(_app(project, "snapshot", held_rec["rev"], "F3", "sheet1"))["address"]
            held_addr_json = json.dumps(held_addr)
            cell = json.loads(_app(project, "read", held_addr_json))
            assert cell["cache"]["lexeme"] == "600" and cell["formula"]["source"] == "D3*E3"

            # 2. E06 fail-closed when PDP (policy) is down.
            _run(project, "stop", "policy")
            err_read = _app(project, "read", held_addr_json, fail=True)
            assert "policy" in err_read.lower(), err_read
            _run(project, "run", "--rm", "--no-deps", "client", "status", "/input/book.xlsx", "held-k1", fail=True)
            _run(project, "up", "-d", "--wait", "policy")
            cell_after = json.loads(_app(project, "read", held_addr_json))
            assert cell_after["cache"]["lexeme"] == "600"

            # 3. Query policy gate & retire.xml replica metadata.
            gate_row = _sql(project, "SELECT epoch || '|' || encode(policy_sha, 'hex') FROM lib_gate")
            epoch_str, pol_hex = gate_row.split("|")
            epoch = int(epoch_str)
            rep_row = _sql(
                project,
                f"SELECT rep.store || '|' || rep.object_id || '|' || rep.ver || '|' || "  # noqa: S608
                f"encode(rep.sha, 'hex') || '|' || a.source || '|' || a.delivery_key "
                f"FROM lib_revision r JOIN lib_acquisition a USING(rev) "
                f"JOIN lib_replica rep ON rep.sha = r.sha AND rep.state = 'held' "
                f"WHERE r.rev = '{retire_rec['rev']}' LIMIT 1",
            )
            store, obj_id, ver, blob_hex, source, delivery_key = rep_row.split("|")

            def proof(tag: str) -> str:
                return f"sha256(convert_to('{tag}', 'UTF8'))"

            # 3a. Default keep policy blocks arm_retirement before expiry/vote.
            _sql(
                project,
                f"SELECT arm_retirement({epoch}, decode('{pol_hex}','hex'), 'tkt_default_block', "
                f"'{store}', '{obj_id}', '{ver}', {proof('p0')}, 'reparse_original')",
                fail=True,
            )

            # 3b. Rehearsal fixture setup only: expire retain_to while keeping D13 policy='keep'.
            # Stage a real backup copy in /originals so live verify_originals keeps it 'held'.
            utility(
                project,
                "originals",
                "sh",
                "-ec",
                'cp "/store/$1" "/store/$2" && chmod 400 "/store/$2"',
                "copy-bak",
                obj_id,
                "obj_e14_bak",
                write=True,
            )
            _sql(
                project,
                f"""
                ALTER TABLE lib_replica DISABLE TRIGGER check_disposal;
                ALTER TABLE lib_replica DISABLE TRIGGER identity_guard;
                UPDATE lib_replica SET retain_to = clock_timestamp() - interval '1 minute'
                  WHERE (store, object_id, ver) = ('{store}', '{obj_id}', '{ver}');
                ALTER TABLE lib_replica ENABLE TRIGGER identity_guard;
                ALTER TABLE lib_replica ENABLE TRIGGER check_disposal;
                ALTER TABLE lib_revision DISABLE TRIGGER identity_guard;
                UPDATE lib_revision SET retain_to = clock_timestamp() - interval '1 minute'
                  WHERE rev = '{retire_rec["rev"]}';
                ALTER TABLE lib_revision ENABLE TRIGGER identity_guard;
                ALTER TABLE lib_acquisition DISABLE TRIGGER immutable;
                UPDATE lib_acquisition SET retain_to = clock_timestamp() - interval '1 minute'
                  WHERE (source, delivery_key) = ('{source}', '{delivery_key}');
                ALTER TABLE lib_acquisition ENABLE TRIGGER immutable;
                INSERT INTO lib_replica(store, object_id, ver, sha, kind, verified_at, retain_to, state)
                  VALUES ('backup', 'obj_e14_bak', 'v1', decode('{blob_hex}','hex'), 'managed',
                          clock_timestamp(), clock_timestamp() + interval '30 days', 'held');
                """,  # noqa: S608  # verify script SQL with local fixture metadata
            )

            # 3c. Insert release vote, then place two holds from distinct owners.
            _sql(
                project,
                f"INSERT INTO pol_release_vote(source,delivery_key,policy_sha,epoch,head_snap,eligible_at,expires,proof) "
                f"VALUES('{source}','{delivery_key}',decode('{pol_hex}','hex'),{epoch},'{retire_snap['snap']}',"
                f"clock_timestamp()-interval '5 minutes',clock_timestamp()+interval '10 minutes',{proof('vote1')})",
            )
            _sql(
                project,
                f"SELECT keep_source({epoch},'hold_legal',decode('{blob_hex}','hex'),'owner_legal','dispute',{proof('hl')})",
            )
            _sql(
                project,
                f"SELECT keep_source({epoch},'hold_audit',decode('{blob_hex}','hex'),'owner_audit','audit',{proof('ha')})",
            )
            withdrawn = _sql(
                project,
                f"SELECT withdrawn IS NOT NULL FROM pol_release_vote "  # noqa: S608  # local fixture metadata
                f"WHERE source='{source}' AND delivery_key='{delivery_key}' LIMIT 1",
            )
            assert withdrawn == "t", "original_hold must withdraw active release_vote"

            # Wrong actor cannot release owner_legal hold.
            _sql(
                project,
                f"SELECT release_hold({epoch},'hold_legal','owner_audit',{proof('bad')})",
                fail=True,
            )
            # Releasing only owner_legal still leaves owner_audit blocking arm_retirement.
            _sql(
                project,
                f"SELECT release_hold({epoch},'hold_legal','owner_legal',{proof('rl')})",
            )
            _sql(
                project,
                f"INSERT INTO pol_release_vote(source,delivery_key,policy_sha,epoch,head_snap,eligible_at,expires,proof) "
                f"VALUES('{source}','{delivery_key}',decode('{pol_hex}','hex'),{epoch},'{retire_snap['snap']}',"
                f"clock_timestamp()-interval '5 minutes',clock_timestamp()+interval '10 minutes',{proof('vote2')})",
            )
            _sql(
                project,
                f"SELECT arm_retirement({epoch}, decode('{pol_hex}','hex'), 'tkt_blocked_audit', "
                f"'{store}', '{obj_id}', '{ver}', {proof('pb')}, 'reparse_original')",
                fail=True,
            )

            # Release final hold (vote2 remains valid & non-withdrawn), arm_retirement (idempotent replay), unlink, finish.
            _sql(
                project,
                f"SELECT release_hold({epoch},'hold_audit','owner_audit',{proof('ra')})",
            )
            armed = _sql(
                project,
                f"SELECT arm_retirement({epoch}, decode('{pol_hex}','hex'), 'tkt_e14_ok', "
                f"'{store}', '{obj_id}', '{ver}', {proof('ok')}, 'reparse_original')",
            )
            assert armed == "t", armed
            armed_replay = _sql(
                project,
                f"SELECT arm_retirement({epoch}, decode('{pol_hex}','hex'), 'tkt_e14_ok', "
                f"'{store}', '{obj_id}', '{ver}', {proof('ok')}, 'reparse_original')",
            )
            assert armed_replay == "f", armed_replay

            # Physical unlink of retired original in originals volume before finish_retirement.
            utility(project, "originals", "rm", "-f", "--", f"/store/{obj_id}", write=True)
            _sql(project, f"SELECT finish_retirement('tkt_e14_ok', {proof('done')})")
            state = _sql(
                project,
                f"SELECT state FROM lib_replica WHERE (store,object_id,ver)=('{store}','{obj_id}','{ver}')",  # noqa: S608
            )
            assert state == "removed", state

            # 4. Cold backup & restore to fresh clone project.
            backup_dir = root / "backup"
            save(project, backup_dir)
            restore(clone, backup_dir)

            # Confirm retired replica stays removed and its physical file does not exist on clone.
            clone_state = _sql(
                clone,
                f"SELECT state FROM lib_replica WHERE (store,object_id,ver)=('{store}','{obj_id}','{ver}')",  # noqa: S608
            )
            assert clone_state == "removed", clone_state
            exists_check = (
                utility(
                    clone,
                    "originals",
                    "sh",
                    "-c",
                    'test ! -e "/store/$1" && echo absent || echo present',
                    "check",
                    obj_id,
                    capture_output=True,
                )
                .stdout.decode()
                .strip()
            )
            assert exists_check == "absent", exists_check

            # Confirm /journal/anchor.json exists on both live project and restored clone.
            for label, proj in (("project", project), ("clone", clone)):
                anchor_check = (
                    utility(
                        proj,
                        "journal",
                        "sh",
                        "-c",
                        "test -f /store/anchor.json && echo present || echo missing",
                        "check-anchor",
                        capture_output=True,
                    )
                    .stdout.decode()
                    .strip()
                )
                assert anchor_check == "present", f"{label} anchor.json {anchor_check}"

            # Confirm held document reads identically after restore.
            restored_cell = json.loads(_app(clone, "read", held_addr_json))
            assert restored_cell["cache"]["lexeme"] == "600" and restored_cell["formula"]["source"] == "D3*E3"

            # 5. Full DR checklist on restored clone.
            report_path = ROOT / "target/reports/retention-dr.json"
            dr = run_dr_check(clone, report_path=report_path)
            assert dr["ok"], dr
            assert dr["data_checksums"] == "on", dr
            assert dr["checksum_failures"] == 0, dr
            assert dr["amcheck_ok"] is True, dr
            assert dr["verify_store_ok"] is True, dr
            assert dr["metrics"]["schema"] == "observability/1", dr
            assert dr["metrics"]["unlinked_open_fds"] == 0, dr

            # 6. Deleting /journal/anchor.json on disposable clone must fail closed in /unidock ready.
            utility(clone, "journal", "rm", "-f", "--", "/store/anchor.json", write=True)
            missing_anchor_out = _app(clone, "ready", fail=True)
            assert "journal" in missing_anchor_out.lower(), missing_anchor_out

            print(
                json.dumps(
                    {
                        "pass": True,
                        "project": project,
                        "clone": clone,
                        "e06_fail_closed": True,
                        "multi_owner_holds": True,
                        "anchor_present_after_restore": True,
                        "missing_anchor_fail_closed": True,
                        "retired_state_after_restore": clone_state,
                        "retired_file_after_restore": exists_check,
                        "held_lexeme_after_restore": restored_cell["cache"]["lexeme"],
                        "dr": {
                            "ok": dr["ok"],
                            "data_checksums": dr["data_checksums"],
                            "checksum_failures": dr["checksum_failures"],
                            "amcheck_ok": dr["amcheck_ok"],
                            "amcheck_detail": dr["amcheck_detail"],
                            "verify_store_ok": dr["verify_store_ok"],
                            "metrics_schema": dr["metrics"]["schema"],
                            "unlinked_open_fds": dr["metrics"]["unlinked_open_fds"],
                        },
                    },
                    ensure_ascii=False,
                )
            )
    finally:
        docker_bin = shutil.which("docker")
        if docker_bin is None:
            raise FileNotFoundError("docker executable not found on PATH")
        for name in (clone, project):
            subprocess.run(  # noqa: S603
                [docker_bin, "compose", "-p", name, "-f", str(ROOT / "deploy/compose.yaml"), "down", "-v"],
                capture_output=True,
                text=True,
                timeout=120,
            )
        os.environ.clear()
        os.environ.update(env_backup)


if __name__ == "__main__":
    main()
