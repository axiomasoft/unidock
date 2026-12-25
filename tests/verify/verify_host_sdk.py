"""Live Docker Compose verification for the Stage 20.1/20.2 HostClient SDK."""
from __future__ import annotations

import json
import os
from pathlib import Path
import time

from adapters.host import (
    AllowlistPolicyHook,
    CollectingResultConsumer,
    DockerClientTransport,
    HostClient,
    SourceDeniedError,
)
from adapters.host.client import HOST, LOCAL
from benchmarks.corpus import RUNS, check, prepare, private
from benchmarks.corpus.run import PROJECT, app, output
from ops.scratch import Scratch
from ops.volumes import compose, fresh


def _wait_ready(client: HostClient, receipt: dict, consumer: CollectingResultConsumer) -> dict:
    for _ in range(30):
        page = client.read_page(receipt, limit=32)
        if page["state"] == "page":
            return client.read_all(receipt, consumer, limit=16, poll_attempts=10, poll_interval_s=0.1)
        check(page == {"state": "pending"}, "unexpected snapshot state")
        time.sleep(0.1)
    raise TimeoutError("snapshot pending timeout")


def exercise(directory: Path) -> None:
    book = (prepare() / "estimates/EST-XLS-SSR-002.xls").read_bytes()
    origin = [
        {"kind": "bundle", "id": "root", "version": "a", "inventory": "first", "ordinal": 1},
        {"kind": "bundle", "id": "inner", "version": "b", "inventory": "second", "ordinal": 0},
    ]
    os.environ["FS_INPUT"] = str(directory)
    os.environ["FS_ALLOWED_PATHS"] = json.dumps([{"occurrence": "slot", "origin": origin}])
    fresh(PROJECT)
    try:
        output("up", "-d", "--wait")
        policy = AllowlistPolicyHook(allowed_paths={"slot": origin})
        local_client = HostClient(DockerClientTransport(project=PROJECT, user=LOCAL), policy=policy)
        host_client = HostClient(DockerClientTransport(project=PROJECT, user=HOST), policy=policy)

        local_m, local_b = local_client.builder.build_direct(book, object_key="sdk_local", delivery_key="sdk_local")
        local_r = local_client.ingest(local_m, local_b)
        arch_m, arch_b = host_client.builder.build_archive_entry(
            book,
            object_key="sdk_arch",
            version_key="1",
            occurrence="slot",
            origin=origin,
            delivery_key="sdk_arch",
        )
        host_r = host_client.ingest(arch_m, arch_b)
        check(host_client.recover_receipt(arch_m) == host_r, "status recovery mismatch")
        check(host_client.ingest(arch_m, arch_b) == host_r, "replay mismatch")

        local_consumer = CollectingResultConsumer()
        host_consumer = CollectingResultConsumer()
        local_summary = _wait_ready(local_client, local_r, local_consumer)
        host_summary = _wait_ready(host_client, host_r, host_consumer)
        check(local_summary["items"] == host_summary["items"] and host_summary["gaps"] == 1, "walk mismatch")

        point_addr = host_consumer.items[0]["address"]
        point = host_client.read_address(host_r, point_addr)
        check(point["item"]["address"] == point_addr, "point read mismatch")

        output("exec", "-T", "policy", "/fasynthes", "revoke", "host/bundle/root/a")
        check(app("reconcile")["epoch"] == 2, "reconciliation")
        try:
            host_client.read_page(host_r)
        except SourceDeniedError:
            pass
        else:
            raise AssertionError("expected SourceDeniedError after revoke")
        check(local_client.read_page(local_r)["state"] == "page", "local grant unaffected")
        print("PASS verify_host_sdk", json.dumps({"local": local_summary, "host": host_summary}))
    finally:
        compose(PROJECT, "down", "-v")


if __name__ == "__main__":
    for key in ("FS_LOCAL", "FS_HOST", "FS_CLIENT_USER", "FS_RUNTIME"):
        os.environ.pop(key, None)
    private(RUNS)
    with Scratch() as tmp:
        exercise(Path(tmp))
