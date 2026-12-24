"""Reproducible, conservative reference index for the Agelto shadow migration."""
from collections import Counter, defaultdict
import json
from pathlib import Path
import re
import sys
import zipfile

from integrations.agelto.inventory import LOCAL, PINS, REPORT, ROOT, SERVICES, require, sha, verify

FOCUS = {"GsfxXmlParser", "GsfxCoreReader", "PdfScanRotation", "PageBatchOcr", "PaddleOcrFallback",
         "PdfPageTextReader", "WindowRepairPlanner", "QuantityFormulaEvaluator", "RegionReplayPublication",
         "WorkbookCursor", "PartialPdfCheckpoint", "RegionPlanner", "RecoveryReconciler", "XlsxCheckpoints", "DocumentIrBuilder"}
PLANS = {
    # Current candidate and local evidence, never authority to switch.
    "gsfx": ("split", "crates/readers/src/office/gsfx.rs", "integrations/agelto/gsfx.py"),
    "workbook": ("split", "crates/readers/src/xlsx", "benchmarks/readers.py"),
    "ocr": ("pending", None, "benchmarks/measure_pdf.py"),
    "mixed": ("split", "experiments/mixed_lines.py", "integrations/agelto/test_map.py"),
    "prepare": ("split", "adapters/host/host-ingest.json", "tests/verify_xls_zip.py"),
    "ir": ("adapt", "adapters/host/host-read.json", "tests/verify_host_read.py"),
    "host": ("retain", None, None),
}


def group(path):
    if path.endswith("/WorkbookCursor.php"):
        return "ir"
    if path.endswith(("/RecoveryReconciler.php", "/PartialPdfCheckpoint.php")):
        return "host"
    if path.endswith("/PdfPageTextReader.php"):
        return "mixed"
    if path.startswith(SERVICES):
        name = path.removeprefix(SERVICES)
        if name.startswith("Prepare/Gsfx/") or path.endswith("/GsfxCoreReader.php"):
            return "gsfx"
        if name.startswith(("Prepare/Spreadsheet/", "Extraction/Spreadsheet/")):
            return "workbook"
        if name.startswith("Prepare/Tools/") and re.search("Pdf|Ocr", name):
            return "ocr"
        if name.startswith("Prepare/"):
            return "prepare"
        if name.startswith(("Intelligence/Ir/", "Intelligence/Regions/", "Intelligence/Workbook/")):
            return "ir"
        if name.startswith(("Intelligence/", "Extraction/", "Analyzers/", "Screening/", "ControLlm/")):
            return "host"
    elif path.startswith("tools/paddle-ocr/"):
        return "ocr"
    elif path.startswith("tools/estimates-kit/"):
        return "host" if path.endswith("position_manifest.rs") else "workbook"
    elif path.startswith("resources/") and ("/ai/" in path or "/schemas/" in path):
        return "host"
    return None


def aliases(path):
    if path.endswith(".php"):
        return [Path(path).stem]
    if path.startswith("tools/"):
        return [path.split("/")[1]]
    # Match the schema ID or prompt/dictionary key in the loaders as well as filenames.
    name = Path(path).name.split(".schema.json")[0].removesuffix(".json")
    return [Path(path).parent.name if name.endswith(".md") else name]


def references(sources, targets):
    symbols = defaultdict(set)
    for path in targets:
        for name in aliases(path):
            symbols[name].add(path)
    refs = {path: {} for path in targets}
    for path, body in sources:
        for line, text in enumerate(body.splitlines(), 1):
            for token in set(re.findall(r"[A-Za-z_][A-Za-z_0-9.-]*", text)):
                for key in {token, token.removesuffix(".json"), token.removesuffix(".schema.json")}:
                    for target in symbols.get(key, ()):
                        if path != target and not (target.startswith("tools/") and path.startswith(
                                "tools/" + target.split("/")[1] + "/")):
                            refs[target].setdefault(path, line)
    return refs


def build(full):
    pins = json.loads(REPORT.read_bytes())["snapshots"]
    snapshots = []
    for rev, row in zip(PINS, pins, strict=True):
        path = LOCAL / (rev + ".zip")
        with zipfile.ZipFile(path) as archive:
            index = archive.read("inventory.json")
        require(sha(index) == row["inventory_sha256"] and row["commit"] == rev, "snapshot mismatch")
        verify(path, index)
        snapshots.append(json.loads(index)["files"])
    materials = ROOT / "materials/agelto"
    lines = (materials / "SHA256SUMS").read_text().splitlines()
    for line in lines:
        digest, name = line.split("  ", 1)
        require(sha((materials / name).read_bytes()) == digest, "material mismatch")
    latest = snapshots[-1]
    targets = [p for p, (_, _, d) in latest.items() if d and group(p)]
    with zipfile.ZipFile(LOCAL / (PINS[-1] + ".zip")) as archive:
        sources = ((p, archive.read(p).decode(errors="replace")) for p, (_, _, d) in latest.items()
                   if d and not p.endswith((".lock", ".lock.json", ".md")))
        refs = references(sources, targets)
    components, counts = {}, defaultdict(Counter)
    for path in targets:
        plan = group(path)
        stats = counts[plan]
        stats["files"] += 1
        stats["no_mention"] += not refs[path]
        stats["test_mention"] += any(p.startswith("tests/") for p in refs[path])
        stats["changed_since_c53"] += latest[path] != snapshots[1].get(path)
        stats["changed_since_dba"] += latest[path] != snapshots[0].get(path)
        if full or Path(path).stem in FOCUS:
            components[path] = dict(plan=plan, sha256=latest[path][2], mentions=refs[path])
    plans = {}
    for key, (action, candidate, evidence) in PLANS.items():
        for path in (candidate, evidence):
            require(not path or (ROOT / path).exists(), "missing destination")
        plans[key] = dict(action=action, candidate=candidate, evidence=evidence,
                          equivalence="unverified", rollback="legacy-only")
    return dict(snapshot=PINS[-1], materials=len(lines), plans=plans, counts=counts,
                scope="all" if full else "focus", components=components, removal=False)


if __name__ == "__main__":
    print(json.dumps(build("--full" in sys.argv), indent=2, sort_keys=True))
