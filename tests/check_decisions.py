"""Offline cross-checks for the decision register and shipped core schemas."""
import hashlib
import re
from pathlib import Path

root = Path(__file__).resolve().parents[1]


def require(condition, detail):
    if not condition:
        raise SystemExit(f"Decision check failed: {detail}")


def check_ids(label, actual, expected):
    require(set(actual) == expected, f"{label} mismatch {sorted(set(actual) ^ expected)}")


decisions = {f"D{i:02}" for i in range(19)}
register = (root / "DECISIONS.md").read_text(encoding="utf-8")
rows = re.findall(r"^\| (D\d+) \| [^|\n]+ \| [^|\n]+ \|$", register, re.M)
check_ids("register", rows, decisions)
require(len(rows) == len(decisions), "duplicate decision")

# Verify shipped core baseline schemas are listed in schemas/SHA256SUMS and match digests.
manifest_lines = [
    ln for ln in (root / "schemas/SHA256SUMS").read_text(encoding="utf-8").splitlines() if ln.strip()
]
manifest = {}
for line in manifest_lines:
    digest, rel = line.split("  ", 1)
    require(rel.startswith("schemas/"), f"schema entry outside schemas/: {rel}")
    manifest[rel] = digest

core_schemas = [
    "schemas/reader/v1/selection.json",
    "schemas/reader/v1/probe.json",
    "schemas/v2/event.json",
    "schemas/host/v1/host-ingest.json",
    "schemas/host/v1/host-response.json",
    "schemas/host/v1/host-read.json",
    *[
        f"schemas/v1/{name}.json"
        for name in "ack address answer block candidate cell envelope gap inventory receipt response task transform".split()
    ],
]
for rel in core_schemas:
    require(rel in manifest, f"unlisted {rel}")
    path = root / rel
    require(path.is_file() and not path.is_symlink(), f"missing {rel}")
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    require(actual == manifest[rel], f"digest mismatch {rel}")

print(f"OK: {len(rows)} decisions, {len(core_schemas)} core schemas verified")
