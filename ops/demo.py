#!/usr/bin/env python3
"""Start the local installation and keep its F3 address for subsequent reads."""
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from benchmarks.fixture import fixture
from ops.scratch import Scratch
from benchmarks.corpus import RUNS, private
from volumes import ROOT, compose


def client(*args):
    return json.loads(compose("fasynthes-local", *args, stdout=-1).stdout)


def control(*args):
    return client("exec", "-T", "app", "/fasynthes", *args)


os.chdir(ROOT)
compose("fasynthes-local", "up", "-d", "--wait", "--wait-timeout", "50")
private(RUNS)
with Scratch() as work:
    directory = Path(work) / "input"
    directory.mkdir()
    directory.chmod(0o755)
    fixture(directory)
    os.environ["FS_INPUT"] = str(directory)
    receipt = client("run", "--rm", "--no-deps", "client", "send", "/input/book.xlsx", "mix001")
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
