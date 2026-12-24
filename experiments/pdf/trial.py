"""Private per-page evidence and public, content-free counters for the fixed 03 inputs."""

import csv
import json
import sys
import time
from collections import Counter
from pathlib import Path
from subprocess import TimeoutExpired

from layers import observe, recognize, tiles
from worker import ROOT, STATS, WORK, encode, inventory, require, sha

sys.path.insert(0, str(ROOT))
from recovery import manifest, setup
from storage import Session, observations, ocr_packets

from benchmarks import corpus


def evaluate(out):
    base = corpus.prepare()
    docs = list(
        corpus.documents(json.loads((corpus.ARCHIVE / "index.json").read_bytes()))
    )
    inputs = [d for d in docs if Path(d["file"]).suffix in (".pdf", ".jpg", ".png")]
    require(len(inputs) == 14, "input inventory")
    summary = []
    for row in inputs:
        path = base / row["file"]
        require(sha(path.read_bytes()) == row["sha"], "source")
        label = path.stem
        sub = out / label
        sub.mkdir()
        start = time.monotonic()
        offset = len(STATS)
        info = (
            inventory(path)
            if path.suffix == ".pdf"
            else {"pages": 1, "files": [], "gaps": []}
        )
        (sub / "inventory.json").write_bytes(encode(info))
        plan = [
            {
                "part": f"p{i + 1}",
                "page": i + 1,
                "ocr": True,
                "object": obj,
                "inventory": sha(encode(info)),
            }
            for i, obj in enumerate(info.get("objects", [None]))
        ]
        require(
            not info["files"] and len(plan) == info["pages"], "03 inventory changed"
        )
        s = Session(path, plan, manifest({"dpi": 144, "original_limit": 16 << 20}))
        counts = Counter()
        reasons = Counter(info["gaps"])
        for n in range(1, info["pages"] + 1):
            try:
                m, a, b = observe(path, n, 144 if path.suffix == ".pdf" else 72)
                counts.update(
                    render=1,
                    glyphs=len(m["native"]["glyphs"]),
                    placements=len(m["raster"]),
                    vectors=m["paths"],
                    annotations=len(m["annotations"]),
                    diff=len(m["differences"]),
                )
                (sub / f"{n}.json").write_bytes(encode(m))
                for kind, im in [("a", a), ("b", b)]:
                    for rect, data in tiles(im):
                        (sub / f"{n}-{kind}-{rect[0]}-{rect[1]}.png").write_bytes(data)
                s.save(
                    f"p{n}",
                    "read",
                    observations(m, a, b),
                    "review" if m["gaps"] else None,
                )
                o = recognize(m, a, b)
                s.save(
                    f"p{n}", "ocr", ocr_packets(n, o), "disputed" if o["gaps"] else None
                )
                (sub / f"{n}.ocr.json").write_bytes(encode(o))
                counts.update(
                    paddle=len(o["paddle"]),
                    tess=len(o["tesseract"]),
                    agreement=sum(c["reason"] == "agreement" for c in o["checks"]),
                )
                issues = set(m["gaps"] + o["gaps"])
                reasons.update(issues)
                counts["gaps"] += int(bool(issues))
                counts["blank"] += int(m["status"] == "render_blank_confirmed")
            except (TimeoutExpired, RuntimeError, ValueError) as err:
                counts["gaps"] += 1
                reasons["not_reviewed"] += 1
                (sub / f"{n}.error").write_text(str(err))
        require(not s.call("pending"), "incomplete")
        sealed = s.call("seal", partial=bool(info["gaps"]))
        for n in range(1, info["pages"] + 1):
            s.image(n, "darkline")
            s.image(n, "poppler")
        (sub / "refs.json").write_bytes(encode(s.refs))
        s.close()
        stats = STATS[offset:]
        summary.append(
            dict(
                input=label,
                sha=row["sha"],
                pages=info["pages"],
                **sealed,
                files=len(info["files"]),
                **{
                    k: counts[k]
                    for k in [
                        "render",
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
                    ]
                },
                ms=round(1000 * (time.monotonic() - start)),
                peak_kib=max(x["rss_kib"] for x in stats),
                reasons=" ".join(f"{k}={v}" for k, v in sorted(reasons.items())),
            )
        )
        print(label, info["pages"], counts, dict(reasons), flush=True)
    with (out / "report.csv").open("w") as f:
        writer = csv.DictWriter(f, fieldnames=summary[0].keys(), lineterminator="\n")
        writer.writeheader()
        writer.writerows(summary)
    require(
        sum(r["pages"] for r in summary) == 35
        and sum(r["render"] for r in summary) == 35
        and not any(
            "paddle_failed" in r["reasons"] or "tesseract_failed" in r["reasons"]
            for r in summary
        ),
        "coverage",
    )
    return summary


if __name__ == "__main__":
    from worker import probe

    probe()
    import tempfile

    dest = Path(tempfile.mkdtemp(dir=WORK))
    print(dest)
    setup(dest)
    evaluate(dest)
