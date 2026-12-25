#!/usr/bin/env python3
"""Start the local installation and keep its F3 address for subsequent reads."""

import argparse
import gzip
import json
import os
from pathlib import Path
import time

from adapters.wire import require, sha
from ops.scratch import Scratch
from ops.volumes import ROOT, compose

FIXTURE_SIZE = 7051
FIXTURE_SHA = "8601f359eee37c8749abb9d19e8aabe9fcf7de23306dfa4ceb5bcf6cd16134f6"


def _read_fixture_bytes(source: Path | None = None) -> bytes:
    explicit = source or (Path(os.environ["FS_FIXTURE"]) if os.environ.get("FS_FIXTURE") else None)
    if explicit is not None:
        raw = explicit.read_bytes()
        data = gzip.decompress(raw) if explicit.suffix == ".gz" else raw
        require(len(data) == FIXTURE_SIZE and sha(data) == FIXTURE_SHA, "book SHA")
        return data
    common_dir = ROOT / "corpus/archive/inputs/common"
    for candidate in sorted(common_dir.glob("*.xlsx.gz")):
        with gzip.open(candidate, "rb") as stream:
            data = stream.read(FIXTURE_SIZE + 1)
        if len(data) == FIXTURE_SIZE and sha(data) == FIXTURE_SHA:
            return data
    raise SystemExit("demo fixture not found")


def write_fixture(target, source: Path | None = None):
    data = _read_fixture_bytes(source)
    with (target / "book.xlsx").open("xb") as file:
        file.write(data)
        os.fchmod(file.fileno(), 0o444)


def client(*args):
    return json.loads(compose("unidock-local", *args, stdout=-1).stdout)


def control(*args):
    return client("exec", "-T", "app", "/unidock", *args)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path, default=None, help="Optional path to demo .xlsx or .xlsx.gz fixture")
    args = parser.parse_args()
    os.chdir(ROOT)
    compose("unidock-local", "up", "-d", "--wait", "--wait-timeout", "50")
    with Scratch() as work:
        directory = Path(work) / "input"
        directory.mkdir()
        directory.chmod(0o755)
        write_fixture(directory, source=args.fixture)
        os.environ["FS_INPUT"] = str(directory)
        receipt = client("run", "--rm", "--no-deps", "client", "send", "/input/book.xlsx", "demo001")
        print(json.dumps(receipt))
        del os.environ["FS_INPUT"]
    rev = receipt["data"]["rev"]
    for _ in range(60):
        state = control("snapshot", rev, "F3", "sheet1")
        if state["state"] in ("failed", "sealed"):
            break
        time.sleep(0.25)
    print(json.dumps(state))
    if "address" not in state:
        raise SystemExit("F3 unavailable")
    address = json.dumps(state["address"], separators=(",", ":"))
    cell = control("read", address)
    if cell["cache"]["lexeme"] != "600" or cell["formula"]["source"] != "D3*E3":
        raise SystemExit("F3 mismatch")
    Path("target").mkdir(exist_ok=True)
    Path("target/local-f3.json").write_text(address + "\n")
    print("target/local-f3.json   F3 = D3*E3   cache = 600")


if __name__ == "__main__":
    main()
