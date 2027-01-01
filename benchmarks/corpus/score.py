"""Evaluator only. Never return gold values in a report."""
from collections import Counter, defaultdict
from decimal import Decimal
import json

from benchmarks.corpus import ROOT, check, encode, scan, sha, summary

FIELDS = ("name", "unit", "quantity", "unit_price_curr", "total_price_curr", "source_position_number")


def column(n):
    letters = ""
    while n:
        n, i = divmod(n-1, 26)
        letters = chr(65+i) + letters
    return letters


def matches(expected, cell, string):
    formula = cell["formula"]
    cache = cell["cache"]
    if isinstance(expected, dict):
        if "error" in expected:
            return cache["state"] == "error" and cache["lexeme"] == expected["error"]
        if "blank" in expected:
            return formula is None and cache["state"] in ("empty", "absent")
        if not formula or formula["source"] != expected["formula"]:
            return False
        expected = expected["cache"]
        if expected is None:
            return cache["state"] == "absent"
    elif formula:
        return False
    if isinstance(expected, str):
        if cell["type"] not in ("inlineStr", "s", "str"):
            return False
        return (string if cell["type"] == "s" else cache.get("lexeme", "")) == expected
    return (cell["type"] == "n" and cache["state"] == "present"
            and Decimal(cache["lexeme"]) == expected)


def compare(parts, cells):
    counts: Counter[str] = Counter()
    issues = []
    for part in parts:
        sheet = part["address"].replace(":", "")
        for number, row in part["rows"].items():
            for n, value in enumerate(row, 1):
                if value is None:
                    continue
                addr = sheet, column(n) + number
                if addr not in cells:
                    status = "missing"
                elif matches(value, *cells[addr]):
                    status = "correct"
                else:
                    status = "wrong"
                counts["fields"] += 1
                counts[status] += 1
                if status != "correct":
                    issues.append([*addr, status])
    return counts, issues


def archive_check(archive, parts):
    entries = archive["entries"]
    if archive["state"] == "missing_directory":
        check(not entries and [p["status"] for p in parts] == ["truncated"], "truncated archive")
        return Counter(archive_partial=1)
    check(archive["state"] == "nested", "unlisted archive")
    for entry, part in zip(entries, parts, strict=True):
        address = "/".join(f"member:{n+1}" for n in entry["origin"])
        check((address, entry["state"], entry["declared"], entry.get("sha")) ==
              (part["address"], part["status"], part["bytes"], part["sha256"]),
              f"archive mismatch {address}")
    return Counter(archive_checked=len(entries), archive_read=sum("sha" in e for e in entries),
                   archive_denied=sum(e.get("delivery") == "origin_denied" for e in entries))


def score(work):
    index, files = scan(work / "archive", True, True)
    run = work / "run"
    report = json.loads((run / "run.json").read_bytes())
    catalog = {r["id"]: r for r in report.pop("catalog")}
    results = report.pop("results")
    if (run / "locations").exists():
        from benchmarks.office.office_check import verify
        report["independent"] = verify(run, index)
        from benchmarks.office import biff_check
        report["biff"] = biff_check.verify(run, index)
    cells: defaultdict[str, dict[tuple[str, str], tuple[dict[str, object], str | None]]] = defaultdict(dict)
    labeled = {r["sha"] for r in index["rows"]
               if "evaluator/common/gold/" + r["code"] + ".json" in files}
    with (run / "observations").open("rb") as stream:
        for line in stream:
            key, part, packet = json.loads(line)
            if key not in labeled:
                continue
            for data in packet.get("records", [packet]):
                for ref, cell in data["cells"].items():
                    addr = part, ref
                    check(addr not in cells[key], "duplicate observation")
                    cells[key][addr] = cell, data["strings"].get(ref)

    def label(path):
        return json.loads(files["evaluator/" + path], parse_float=Decimal)

    estimates = {f["code"]: f for f in label("estimates/manifest.json")["fixtures"]}
    totals: defaultdict[str, Counter[str]] = defaultdict(Counter)
    rows = []
    check(set(results) == {r["sha"] for r in index["rows"]}, "missing input")
    for row in index["rows"]:
        key, fmt, code = row["sha"], row["format"], row["code"]
        result = results[key]
        snap = catalog.get(key)
        check(bool(snap) == (result["result"] == "accepted"), "unaccounted revision")
        sealed = snap and snap["state"] == "sealed"
        stats = Counter(inputs=1, verified=1, accepted=int(bool(snap)), sealed=int(bool(sealed)),
                        refused=int(not snap), failed=int(bool(snap and not sealed)),
                        raw_bytes=row["bytes"], gzip_bytes=row["gzip_bytes"],
                        fields=0, correct=0, wrong=0, missing=0, parts=0, read=0, gaps=0,
                        unknown=0, labeled=0, estimate_fields=0, estimate_missing=0,
                        estimate_correct=0, confirmations=0, false_confirmations=0, usd8=0)
        gold = "common/gold/" + code + ".json"
        parts = label(gold)["parts"] if "evaluator/" + gold in files else []
        if snap is not None and sealed:
            stats["parts"] = len(snap["parts"])
            stats["read"] = sum(p[1] == "stored" for p in snap["parts"])
            stats["empty"] = sum(p[1] == "empty" for p in snap["parts"])
            stats["gaps"] = sum(p[1] == "gap" for p in snap["parts"])
            check(not parts or len(parts) == stats["parts"], "technical inventory mismatch")
        elif parts:
            stats["parts"] = stats["gaps"] = len(parts)
        else:
            stats["unknown"] = 1
        if fmt == "zip":
            stats.update(archive_check(result["archive"], parts))
        if fmt == "xlsx" and parts:
            counts, result["field_issues"] = compare(parts, cells[key])
            stats.update(counts)
        if key in report.get("biff", {}).get("books", {}):
            counts = report["biff"]["books"][key]["counts"]
            stats.update({k: counts[k] for k in ("fields", "correct", "wrong", "missing")})
        fixture = estimates.get(code)
        if fixture and fixture["gold_path"]:
            data = label(fixture["gold_path"].removeprefix("resources/corpus/"))
            fields = sum(r.get(k) not in (None, "") for e in data["estimates"]
                         for r in e["rows"] for k in FIELDS)
            stats.update(labeled=1, estimate_fields=fields, estimate_missing=fields,
                         estimates=len(data["estimates"]), estimate_rows=sum(
                             len(e["rows"]) for e in data["estimates"]))
            result["analysis"] = "disabled"
        for i, turn in enumerate(report["passes"], 1):
            stats[f"sender_us_{i}"] = round(turn["sender_seconds"][key] * 1_000_000)
        stats["original_bytes"] = row["bytes"] if snap else 0
        stats["all_parts_read"] = int(bool(sealed) and stats["parts"] == stats["read"])
        totals[fmt].update(stats)
        totals["all"].update(stats)
        rows.append(dict(code=code, sha=key, format=fmt, snapshot=snap, stats=stats, **result))
    check(totals["all"]["labeled"] == 32 and totals["all"]["estimate_rows"] == 1343, "gold")
    tool_paths = {
        "corpus.py": ROOT / "benchmarks/corpus/core.py",
        "corpus_run.py": ROOT / "benchmarks/corpus/run.py",
        "corpus_score.py": ROOT / "benchmarks/corpus/score.py",
        "volumes.py": ROOT / "ops/volumes.py",
        "office_check.py": ROOT / "benchmarks/office/office_check.py",
        "biff_check.py": ROOT / "benchmarks/office/biff_check.py",
    }
    files_used = {name: sha(path.read_bytes()) for name, path in tool_paths.items()}
    report.update(inventory=summary(index, files), rows=rows, totals=totals,
                  tools=files_used, rules=files_used["corpus_score.py"], protocol="native-regression/4")
    (work / "report.json").write_bytes(encode(report))
    print("summary", totals["all"])
