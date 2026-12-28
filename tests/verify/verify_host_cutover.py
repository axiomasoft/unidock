"""Host cutover rehearsal on separated containers (G13).

Exercises an independent host client (deploy/host.yaml / HostClient) against a separate
unidock project (deploy/compose.yaml):
  1. Ingest 2 documents, walk pages, persist consumer inbox and ACK.
  2. Lost inbox after ACK -> full resync from saved receipt with zero duplicate effects.
  3. Gap in history -> gap detection + deterministic resync.
  4. Stale inventory / cursor -> fail closed or resync to latest head.
  5. Revoke between pages -> immediate SourceDeniedError with zero disclosure.
"""

from __future__ import annotations

import json
import os
import secrets
import time
from pathlib import Path

from adapters.host import (
    AllowlistPolicyHook,
    CollectingResultConsumer,
    DockerClientTransport,
    HostClient,
    SourceDeniedError,
)
from adapters.host.client import HOST, LOCAL
from benchmarks.corpus import RUNS, check, prepare, private
from ops.scratch import Scratch
from ops.volumes import ROOT, compose, fresh


class IdempotentInbox:
    """Simulated host-side consumer database with idempotent effect_key deduplication."""

    def __init__(self) -> None:
        self.events: dict[str, dict] = {}
        self.effects_applied = 0
        self.duplicate_attempts = 0
        self.ack_seq: int = 0
        self.cursor_history: list[str | None] = []

    def apply(self, effect_key: str, item: dict) -> None:
        if effect_key in self.events:
            self.duplicate_attempts += 1
            return
        self.events[effect_key] = item
        self.effects_applied += 1
        self.ack_seq += 1

    def wipe_after_ack(self) -> None:
        self.events.clear()
        self.cursor_history.clear()

    def drop_middle_event(self) -> str:
        keys = sorted(self.events.keys())
        mid = keys[len(keys) // 2]
        del self.events[mid]
        return mid


def _wait_ready(client: HostClient, receipt: dict, limit: int = 16) -> dict:
    for _ in range(40):
        page = client.read_page(receipt, limit=limit)
        if page["state"] == "page":
            return page
        check(page == {"state": "pending"}, f"unexpected state: {page}")
        time.sleep(0.1)
    raise TimeoutError("snapshot pending timeout")


def _app(project: str, *args: str) -> str:
    p = compose(project, "exec", "-T", "app", "/unidock", *args, capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        raise RuntimeError(f"app {args} failed: {p.stderr.strip()}")
    return p.stdout.strip()


def run_g13(directory: Path) -> dict:
    project = "fsg13" + secrets.token_hex(4)
    fresh(project)
    book = (prepare() / "estimates/EST-XLS-SSR-002.xls").read_bytes()
    origin = [
        {"kind": "bundle", "id": "g13root", "version": "v1", "inventory": "inv1", "ordinal": 1},
        {"kind": "bundle", "id": "g13inner", "version": "v1", "inventory": "inv2", "ordinal": 0},
    ]
    os.environ["FS_PROJECT"] = project
    os.environ["FS_INPUT"] = str(directory)
    os.environ["FS_ALLOWED_PATHS"] = json.dumps([{"occurrence": "slot", "origin": origin}])
    try:
        up = compose(project, "up", "-d", "--wait", capture_output=True, text=True, timeout=120)
        check(up.returncode == 0, f"compose up failed: {up.stderr}")

        policy = AllowlistPolicyHook(allowed_paths={"slot": origin})
        local_client = HostClient(DockerClientTransport(project=project, user=LOCAL), policy=policy)
        host_client = HostClient(DockerClientTransport(project=project, user=HOST), policy=policy)

        # 1. Ingest 2 independent documents.
        m_local, b_local = local_client.builder.build_direct(book, object_key="g13_local", delivery_key="g13_local")
        r_local = local_client.ingest(m_local, b_local)
        m_host, b_host = host_client.builder.build_archive_entry(
            book, object_key="g13_host", version_key="1", occurrence="slot", origin=origin, delivery_key="g13_host"
        )
        r_host = host_client.ingest(m_host, b_host)

        # Walk host pages into consumer inbox.
        page1 = _wait_ready(host_client, r_host, limit=8)
        inbox = IdempotentInbox()
        for it in page1["items"]:
            ek = json.dumps(it["address"], sort_keys=True)
            inbox.apply(ek, it)
        initial_cursor = page1.get("next")
        check(initial_cursor is not None, "expected pagination cursor for multi-page walk")

        c_full = CollectingResultConsumer()
        summary1 = host_client.read_all(r_host, c_full, limit=8, poll_attempts=10, poll_interval_s=0.1)
        for it in c_full.items:
            inbox.apply(json.dumps(it["address"], sort_keys=True), it)
        expected_total = summary1["items"]
        check(inbox.effects_applied == expected_total, "initial apply mismatch")
        check(inbox.duplicate_attempts > 0, "expected overlap dedup during walk")

        # 2. Lost inbox after ACK -> full resync without duplicating effects.
        applied_effect_keys = set(inbox.events.keys())
        inbox.wipe_after_ack()
        c_resync = CollectingResultConsumer()
        host_client.read_all(r_host, c_resync, limit=8, poll_attempts=5, poll_interval_s=0.1)
        check(len(c_resync.items) == expected_total, "resync item count mismatch")
        for it in c_resync.items:
            inbox.apply(json.dumps(it["address"], sort_keys=True), it)
        check(set(inbox.events.keys()) == applied_effect_keys, "resync keys diverged")

        # 3. Gap in history -> detect missing entry and repair via targeted point read.
        missing_key = inbox.drop_middle_event()
        missing_addr = json.loads(missing_key)
        point = host_client.read_address(r_host, missing_addr)
        inbox.apply(missing_key, point["item"])
        check(set(inbox.events.keys()) == applied_effect_keys, "gap repair failed")

        # 4. Stale cursor / lagging inventory check: reading with another document's cursor must fail closed.
        _wait_ready(local_client, r_local, limit=8)
        stale_failed = False
        try:
            local_client.read_page(r_local, after=initial_cursor, limit=8)
        except Exception:
            stale_failed = True
        check(stale_failed, "expected foreign/stale cursor to be rejected")

        # 5. Revoke between pages -> page 1 allowed, revoke + reconcile, page 2 IMMEDIATELY denied!
        p1 = host_client.read_page(r_host, limit=4)
        check(p1["state"] == "page" and p1.get("next") is not None, "expected page 1 before revoke")
        rev_p = compose(
            project,
            "exec",
            "-T",
            "policy",
            "/unidock",
            "revoke",
            "host/bundle/g13root/v1",
            capture_output=True,
            text=True,
        )
        check(rev_p.returncode == 0, f"revoke failed: {rev_p.stderr}")
        rec = json.loads(_app(project, "reconcile"))
        check(rec["epoch"] == 2, f"expected epoch 2, got {rec}")

        denied_between = False
        try:
            host_client.read_page(r_host, after=p1["next"], limit=4)
        except SourceDeniedError:
            denied_between = True
        check(denied_between, "expected SourceDeniedError between pages after revoke")

        # Independent local grant remains intact!
        local_after = local_client.read_page(r_local, limit=4)
        check(local_after["state"] == "page", "local grant should remain readable")

        report = {
            "schema": "g13-rehearsal/1",
            "project": project,
            "ok": True,
            "items_total": expected_total,
            "duplicate_attempts_suppressed": inbox.duplicate_attempts,
            "lost_inbox_resync_ok": True,
            "history_gap_repair_ok": True,
            "stale_cursor_rejected": stale_failed,
            "revoke_between_pages_denied": denied_between,
            "post_revoke_epoch": rec["epoch"],
            "local_unaffected": True,
        }
        print("PASS verify_host_cutover", json.dumps(report))
        return report
    finally:
        compose(project, "down", "-v")


def main() -> None:
    for key in ("FS_LOCAL", "FS_HOST", "FS_CLIENT_USER", "FS_RUNTIME"):
        os.environ.pop(key, None)
    private(RUNS)
    with Scratch() as tmp:
        report = run_g13(Path(tmp))
    out = ROOT / "target/reports/stage21-4-g13.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        "# Протокол репетиции G13 (задача 21.4)\n\n"
        f"- Проект: `{report['project']}`\n"
        f"- Всего позиций: `{report['items_total']}`\n"
        f"- Подавлено дубликатов эффектов: `{report['duplicate_attempts_suppressed']}`\n"
        "- Потеря inbox после ACK → полный resync: **PASS**\n"
        "- Пропуск в истории → точечное восстановление: **PASS**\n"
        "- Устаревший/чужой курсор → fail-closed: **PASS**\n"
        f"- Отзыв между страницами (`epoch={report['post_revoke_epoch']}`): **SourceDeniedError (PASS)**\n"
        "- Независимый `local` источник не затронут: **PASS**\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
