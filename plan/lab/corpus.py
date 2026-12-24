"""Read the pinned synthetic fixtures only. Never follow includes or external links."""
import collections
import gzip
import hashlib
import io
import json
from pathlib import Path
import sys
import xml.etree.ElementTree as ET
import zipfile

PIN = "dcb3df83a7b770d7ddbe4290c0b4ac7c59ef49e84b0268868cecb2002546cc02"


def require(condition, label):
    if not condition:
        raise ValueError(label)


def inspect_book(code, data, counts, examples):
    # These pinned small examples use sheetN.xml. Not a general XLSX reader.
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        sheets = ET.fromstring(z.read("xl/workbook.xml")).findall(".//{*}sheet")
        for number, sheet in enumerate(sheets, 1):
            counts["sheets"] += 1
            if sheet.get("state", "visible") != "visible":
                counts["hidden"] += 1
            xml = ET.fromstring(z.read(f"xl/worksheets/sheet{number}.xml"))
            counts["merges"] += len(xml.findall(".//{*}mergeCell"))
            for cell in xml.findall(".//{*}c"):
                counts["cells"] += 1
                formula = cell.find("{*}f")
                if formula is None:
                    continue
                counts["formulas"] += 1
                value = cell.find("{*}v")
                if value is None:
                    counts["absent"] += 1
                elif not value.text:
                    counts["empty"] += 1
                key = (code, number, cell.get("r"))
                require(key not in examples, "duplicate address")
                examples[key] = (formula.text, None if value is None else value.text or "")


def main(root):
    raw = (root / "manifest.json").read_bytes()
    require(hashlib.sha256(raw).hexdigest() == PIN, "Unreviewed manifest revision")
    manifest = json.loads(raw)
    require(manifest["origin"] == manifest["rights"] == "synthetic", "rights")
    formats, counts, examples, seen = collections.Counter(), collections.Counter(), {}, set()
    for fixture in manifest["fixtures"]:
        path = (root / fixture["source_path"]).resolve(strict=True)
        require(path.is_relative_to(root) and path.suffix == ".gz", "source path")
        size = fixture["size_bytes"]
        with gzip.open(path, "rb") as source:
            data = source.read(size + 1)
        require(len(data) == size, "unexpected size")
        digest = hashlib.sha256(data).hexdigest()
        require(digest == fixture["sha256"], "digest mismatch")
        seen.add(digest)
        kind = fixture["source_format"]
        formats[kind] += 1
        counts["bytes"] += size
        if kind == "xlsx":
            inspect_book(fixture["code"], data, counts, examples)
    require(examples["MIX-XLSX-001", 1, "F3"] == ("D3*E3", "600"), "cached formula")
    require(examples["SPEC-XLSX-002", 1, "D3"] == ("'[1]Прайс'!B2", None), "absent cache")
    require(examples["RATE-XLSX-001", 1, "E3"][1] == "1.250", "lexeme")
    print("verified", formats.total(), "unique", len(seen), dict(sorted(formats.items())))
    print("counts", dict(sorted(counts.items())))
    print("OK cached, absent, original spelling")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(strict=True))
