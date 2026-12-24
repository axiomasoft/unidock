"""Entrypoint for the isolated E05 profile. All document-level evidence stays private."""

import json
import os
import random
import resource
import tempfile
import time
from pathlib import Path

import controls
import orientation
import recovery
import slots
import trial
from layers import independent
from worker import BINARY, ROOT, STATS, encode, require, sha


def admit(operations, purpose):
    # No production profile or indirect fallback path before D15.
    return purpose == "trial" and all(
        operations.get(key) for key in ("ru_probe", "isolation", "independent")
    )


def run():
    require(__debug__ and os.environ.get("FS_SOCKET"), "private cluster")
    root = Path(tempfile.mkdtemp(prefix="e05-", dir=ROOT / "corpus/runs"))
    print("private evidence", root)
    started = time.monotonic()
    recovery.setup(root)
    inputs = trial.corpus.prepare()
    evidence = controls.check(inputs)
    angles = orientation.controls()
    (root / "angles.json").write_bytes(encode(angles))
    evidence["geometry"] = {
        k: {
            "count": len(angles),
            "over1": sum(r[k] > 1 for r in angles),
            "max": max(r[k] for r in angles),
            "joint": sum(r["joint"] for r in angles) if k == "poppler" else None,
        }
        for k in ("darkline", "poppler")
    }
    policy = {
        "ru_probe": True,
        "isolation": True,
        "independent": independent(("darkline", "paddle"), ("poppler", "tesseract")),
        "strict_renderer": "poppler",
        "automatic_confirmation": False,
        "production": False,
        "disabled": [
            "darkline.strict_address",
            "auto_skip_raster",
            "full_page_ocr_dense_vector",
            "full_page_ocr_dense_text",
            "raw_user_unit",
            "merged_text",
            "explicit_engine",
            "attachments_list_only",
            "ocr_as_proof",
            "table_as_proof",
        ],
    }
    require(
        admit(policy, "trial")
        and not admit(policy, "production")
        and not admit(dict(policy, ru_probe=False), "trial"),
        "readiness",
    )
    evidence["ops"] = policy
    evidence["reader"] = recovery.manifest({"dpi": 144, "original_limit": 16 << 20})
    evidence["labels_sha"] = sha(
        Path(slots.__file__).with_name("numbers.json").read_bytes()
    )
    numbers = slots.test(inputs)
    (root / "slots.json").write_bytes(encode(numbers))
    evidence["slots"] = {
        k: {
            field: sum(r[field] for r in numbers if r["engine"] == k)
            for field in ("exact", "address", "joint", "miss", "comma", "ms")
        }
        for k in ("paddle", "tesseract")
    }
    evidence.update(recovery.exercise())
    (root / "synthetic.json").write_bytes(encode(evidence))
    results = trial.evaluate(root)
    (root / "worker-times.json").write_bytes(encode(STATS))
    evidence["regression"] = {
        k: sum(r[k] for r in results)
        for k in (
            "pages",
            "render",
            "files",
            "blocks",
            "bytes",
            "png",
            "glyphs",
            "placements",
            "vectors",
            "annotations",
            "diff",
            "paddle",
            "tess",
            "agreement",
            "gaps",
            "blank",
            "ms",
        )
    }
    require(
        evidence["reader"]
        == recovery.manifest({"dpi": 144, "original_limit": 16 << 20}),
        "reader_changed",
    )
    evidence["sample_seed"] = 500317492
    sample = random.Random(evidence["sample_seed"]).sample(range(16, 316), 15)
    evidence["sample"] = sample
    evidence["performance"] = {
        k: {
            "calls": len(v),
            "ms": sum(x["us"] for x in v) // 1000,
            "peak_kib": max(x["rss_kib"] for x in v),
            "failed": sum(x["exit"] != 0 for x in v),
        }
        for k in sorted({x["op"] for x in STATS})
        if (v := [x for x in STATS if x["op"] == k])
    }
    evidence.update(
        binary=BINARY,
        elapsed_ms=round((time.monotonic() - started) * 1000),
        supervisor_peak_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        report_sha=sha((root / "report.csv").read_bytes()),
        corpus=trial.corpus.VERSION,
    )
    (root / "acceptance.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    )
    print(
        "E05 PASS",
        root.name,
        sha((root / "acceptance.json").read_bytes()),
        evidence["regression"],
    )


if __name__ == "__main__":
    run()
