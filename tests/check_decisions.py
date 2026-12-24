"""Offline cross-checks for the decision register and its P04 baseline."""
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
experiments = {f"E{i:02}" for i in range(1, 16)}
reports = {f"{i:02}" for i in range(1, 12)}
register = (root / "DECISIONS.md").read_text()
rows = re.findall(r"^\| (D\d+) \| [^|\n]+ \| [^|\n]+ \|$", register, re.M)
check_ids("register", rows, decisions)
require(len(rows) == len(decisions), "duplicate decision")

roadmap = (root / "plan/README.md").read_text()
links = re.findall(r"^\| [^|\n]+ \| ([\d, ]+) \| (D[^|\n]+) \|", roadmap, re.M)
check_ids("report map", re.findall(r"\d+", " ".join(r for r, _ in links)), reports)
refs = " ".join(ids for _, ids in links)
check_ids("decision map", re.findall(r"\bD\d+\b", refs), decisions)
check_ids("experiment map", re.findall(r"\bE\d+\b", refs), experiments)

gemini = root / "research/gemini"
checks = (gemini / "review/checks.md").read_text()
hashes = re.findall(r"^([a-f0-9]{64})  (\d{2}\.+md)$", checks, re.M)
check_ids("report fingerprints", [name[:2] for _, name in hashes], reports)
for expected, name in hashes:
    body = (gemini / "reports" / name).read_bytes()
    require(hashlib.sha256(body).hexdigest() == expected, name)

# Compare the shipped P04 schemas, including the transform adopted in E05.
baseline = {
    "schemas/reader/v1/selection.json": "p031/readers.schema.json",
    "schemas/reader/v1/probe.json": "p031/probe.json",
    "schemas/v2/event.json": "p031/event-v2.json",
    "adapters/host/host-ingest.json": "p032/host-ingest.json",
    "adapters/host/host-response.json": "p032/host-response.json",
}
for name in "ack address answer block candidate cell envelope gap inventory receipt response task transform".split():
    baseline[f"schemas/v1/{name}.json"] = f"v1/{name}.json"
manifest = (root / "schemas/SHA256SUMS").read_text().splitlines()
listed = {line.split("  ", 1)[1] for line in manifest}
for current, original in baseline.items():
    require(current in listed, f"unlisted {current}")
    require((root / current).read_bytes() == (root / "plan/contracts" / original).read_bytes(), current)

print(f"OK: {len(rows)} decisions, {len(experiments)} experiments, "
      f"{len(reports)} reports, {len(baseline)} P04 schemas")
