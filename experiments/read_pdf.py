"""Private, local E05 reader for one prepared corpus entry or the synthetic mixed fixture."""

import argparse
import base64
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from benchmarks import corpus

sys.path.insert(0, str(corpus.ROOT / "experiments/pdf"))
from layers import observe, recognize
from recovery import manifest, setup
from storage import Session, observations, ocr_packets, record
from worker import ACTIVE, WORK, encode, inventory, probe, require, sha


def read(path, ref, dpi):
    probe()
    is_pdf = path.suffix == ".pdf"
    if not is_pdf:
        dpi = 72
    info = (
        inventory(path)
        if is_pdf
        else {"pages": 1, "files": [], "gaps": [], "objects": [None]}
    )
    require(len(info["objects"]) == info["pages"], "incomplete_inventory")
    locators = [
        {
            "part": f"p{n}",
            "page": n,
            "object": obj,
            "ocr": True,
            "inventory": sha(encode(info)),
        }
        for n, obj in enumerate(info["objects"], 1)
    ]
    locators.extend(
        {"part": f"e{i}", "entry": i, "spec": f["spec"], "path": f["path"]}
        for i, f in enumerate(info["files"])
    )
    s = Session(path, locators, manifest({"dpi": dpi, "source": "local"}))
    reasons = list(info["gaps"])
    try:
        for n in range(1, info["pages"] + 1):
            m, a, b = observe(path, n, dpi)
            reasons.extend(m["gaps"])
            s.save(
                f"p{n}", "read", observations(m, a, b), "review" if m["gaps"] else None
            )
            o = recognize(m, a, b)
            reasons.extend(o["gaps"])
            s.save(f"p{n}", "ocr", ocr_packets(n, o), "disputed" if o["gaps"] else None)
        for i, attachment in enumerate(info["files"]):
            part = f"e{i}"
            if attachment["gap"]:
                reasons.append(attachment["gap"])
            body = base64.b64decode(attachment["base64"], validate=True)
            require(sha(body) == attachment["sha"], "attachment")
            s.save(
                part,
                "read",
                [record(part, "embedded", {"entry": i}, attachment)],
                attachment["gap"],
            )
        require(not s.call("pending"), "pending")
        s.call("seal", partial=bool(info["gaps"]))
        result = {
            "confirmed": False,
            "tesseract": ACTIVE.manifest(),
            "review": sorted(set(reasons)),
            "pages": info["pages"],
        }
        if ref:
            require(ref in s.refs, "unknown reference")
            result["address"], result["sha"] = s.refs[ref]
            item = s.read(ref)
            result["value"] = (
                {"verified_pixels": item.size} if hasattr(item, "size") else item
            )
        else:
            result["addresses"] = [s.refs[k][0] for k in sorted(s.refs)]
        print(json.dumps(result, ensure_ascii=False))
    finally:
        s.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name", help="mixed or a prepared file code")
    parser.add_argument(
        "ref", nargs="?", help="e.g. p5-hidden, p5-tesseract3, e2-embedded"
    )
    parser.add_argument("--dpi", type=int, default=144, choices=[72, 144, 240, 300])
    args = parser.parse_args()
    require(os.getenv("FS_SOCKET") and __debug__, "run under tests/cluster.sh")
    for cwd, hash_file in (
        (corpus.ROOT, WORK / "binaries.sha"),
        (WORK, corpus.ROOT / "engines/darkline/control.lock"),
        (WORK, corpus.ROOT / "engines/darkline/upstream.lock"),
    ):
        subprocess.run(["sha256sum", "--quiet", "-c", hash_file], cwd=cwd, check=True)
    base = corpus.prepare()
    choices = {
        p.stem: p for p in base.glob("*/*") if p.suffix in (".pdf", ".jpg", ".png")
    }
    choices["mixed"] = WORK / "mixed.pdf"
    require(args.name in choices, "unknown source")
    with tempfile.TemporaryDirectory(dir=WORK) as tmp:
        setup(Path(tmp))
        read(choices[args.name], args.ref, args.dpi)


if __name__ == "__main__":
    main()
