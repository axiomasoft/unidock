"""Offline neutral DOCX table projection check over a D18 export.

Contains zero domain schemas, header lexicons, or field rules. Optional row
projection is driven solely by an external JSON specification (`--spec`).
"""
import argparse
import json
from pathlib import Path
import re

from adapters.host.projections.docx_tables import extract_tables, project_rows
from benchmarks.corpus import ARCHIVE, VERSION, check, documents, scan
from benchmarks.storage import batch
from ops.volumes import digest


def _load_spec(path: Path | None) -> dict | None:
    if path is None:
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    check(
        isinstance(raw, dict)
        and isinstance(raw.get("header"), list)
        and isinstance(raw.get("fields"), list)
        and len(raw["header"]) == len(raw["fields"]),
        "invalid projection spec",
    )
    return {"header": raw["header"], "fields": raw["fields"]}


def measure(folder: Path, spec: dict | None = None):
    index, _files = scan(ARCHIVE, True)
    by_sha = {d["sha"]: d for d in documents(index)}
    manifest, rows = batch.read_run(folder)
    evaluated, details = [], {}
    for row in rows:
        doc = by_sha[row["sha"]]
        if doc["format"] != "docx":
            continue
        code = doc["code"]
        path = folder / row["details"]
        check(
            re.fullmatch("[0-9a-f]{64}", row["id"])
            and row["details"] == row["id"] + ".jsonl"
            and digest(path) == row["pages_sha256"],
            "export",
        )
        with path.open("rb") as stream:
            by_part = {}
            for line in stream:
                for it in json.loads(line)["items"]:
                    p = it["address"]["part"]
                    if p.startswith("part"):
                        by_part.setdefault(p, []).append(it)
        tables = [
            t
            for p in sorted(by_part, key=lambda x: int(x[4:]))
            for t in extract_tables(by_part[p])
        ]
        projected_rows = (
            project_rows(tables, header=spec["header"], fields=spec["fields"])
            if spec is not None
            else []
        )
        details[code] = {
            "tables": len(tables),
            "rows": sum(len(t.rows) for t in tables),
            "max_columns": max((t.column_count for t in tables), default=0),
            "projected_rows": len(projected_rows),
        }
        evaluated.append(
            dict(
                code=code,
                accepted=True,
                complete=row["state"] == "stored",
                targets=[],
                external_calls=0,
                false_confirmations=0,
            )
        )
    check(details, "no docx documents")
    return (
        dict(scope="probe", run="docx_tables", modes=dict(code=evaluated)),
        dict(
            client=manifest["client"],
            corpus=VERSION,
            method="docx-tables/2",
            documents=details,
            confirmed=0,
        ),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--spec", type=Path, help="External JSON with header and fields arrays")
    parser.add_argument("--progress", type=Path)
    args = parser.parse_args()
    series, summary = measure(args.folder, spec=_load_spec(args.spec))
    if args.progress:
        args.progress.write_text(json.dumps(series, indent=2, sort_keys=True) + "\n")
    print(json.dumps(summary, indent=2, sort_keys=True))
