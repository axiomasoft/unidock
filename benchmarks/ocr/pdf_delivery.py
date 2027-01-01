"""Exercise the actual PDF reader, placement metadata, operator trust gates and OCR wire records."""

import hashlib
import json
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from adapters.ocr.contracts import ObservationWireCodec
from adapters.ocr.service.local import observe_page
from adapters.ocr.service.socket_server import verify
from benchmarks.corpus.snapshot_native import read_native_document
from benchmarks.ocr.pdf_profile import SERIES, cases
from ops.scratch import Scratch

ROOT = Path(__file__).resolve().parents[2]


# Fixed after the structural policy was frozen at 22ff5db.
DELIVERY_HOLDOUT = ("1152.38", "000250", "666 809", "212572200")


def observe(path: Path, body: bytes, method: str, validator: Draft202012Validator) -> tuple[dict[str, Any], ...]:
    path.write_bytes(body)
    document = read_native_document(body)
    if document["probe"].get("result") != "supported":
        raise ValueError("PDF reader required")
    (block,) = document["blocks"]
    (record,) = block["data"]["records"]
    request = {key: record[key] for key in ("page", "object", "rotate", "operators")}
    for key in ("operator_gap", "jbig2_lossy_substitution_risk"):
        if key in record:
            request[key] = record[key]
    if any(key in record for key in ("image_gap", "annotation_gap", "annotations")):
        request["page_metadata_incomplete"] = True
    source = hashlib.sha256(body).hexdigest()
    request.update(
        method=method,
        sha=source,
        images=[r["object"] for r in record["image_resources"]],
        v=1,
        bytes=len(body),
        wire_version=2,
        chunked=True,
    )
    rows = observe_page(path, request, wire_version=2).records
    ObservationWireCodec.validate_word_refs(list(rows))
    for i, row in enumerate(rows, 1):
        validator.validate(
            dict(v=2, page=1, row=i, cells={}, strings={}, source_sha=source, method=method, observation=row)
        )
    return tuple(rows)


def matches(rows: tuple[dict[str, Any], ...], kind: str, expected: str) -> bool:
    region = rows[0]
    native = [r["text"] for r in rows if r["kind"] == "native" and r["layer"] == "visible"]
    words = [r for r in rows if r["kind"] == "word"]
    if kind == "blank":
        return region["status"] == "EMPTY_RENDER" and not words and not native
    if kind in ("digital", "order"):
        return region["status"] == "NATIVE_ONLY" and not words and " ".join(" ".join(native).split()) == expected
    if kind == "hidden" and "hidden_layer" not in region["gaps"]:
        return False
    if kind == "scan" and sum(r["kind"] == "placement" for r in rows) != 1:
        return False
    profiles = {r["profile"] for r in words}
    if native or region["status"] != "OK" or "prepared" not in profiles:
        return False
    return all(" ".join(r["text"] for r in words if r["profile"] == profile) == expected for profile in profiles)


def main() -> None:
    validator = Draft202012Validator(json.loads((ROOT / "schemas/ocr/v2/observation.json").read_bytes()))
    method = verify()
    failures = 0
    with Scratch() as root:
        path = Path(root) / "page.pdf"
        for name, labels in {**SERIES, "delivery_holdout": DELIVERY_HOLDOUT}.items():
            report: dict[str, dict[str, int]] = {}
            for kind, expected, body in cases(labels):
                rows = observe(path, body, method, validator)
                result = report.setdefault(kind, dict(count=0, exact=0))
                result["count"] += 1
                exact = matches(rows, kind, expected)
                result["exact"] += int(exact)
                failures += int(not exact)
            print(json.dumps({name: report}, sort_keys=True), flush=True)
    if failures:
        raise ValueError("reader and OCR delivery regression")


if __name__ == "__main__":
    main()
