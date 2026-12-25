"""Private per-page observations. No labels, publication or training."""
import json
import os
import resource
import sys
import time
from pathlib import Path

from adapters.ocr.layout.align import align
from adapters.ocr.layout.page import clockwise, decide, score, read, pt, chain, inverse  # noqa: F401
from experiments.pdf_placement import prepare, worker
from ops.scratch import Scratch
from benchmarks.storage import batch
from benchmarks.ocr.measure_pdf import track_workers

def cpu():
    usage = resource.getrusage(resource.RUSAGE_SELF)
    return usage.ru_utime + usage.ru_stime + sum(s["cpu_s"] for s in worker.STATS)


def anchors(export, path):
    # Only for the offline corpus. A saved export does not authorize live access.
    sha = worker.sha(path.read_bytes())
    manifest, rows = batch.read_run(export)
    row, = (r for r in rows if r["sha"] == sha)
    worker.require(row["format"] == "pdf" and row["state"] == "partial", "D18")
    records = list(batch.pages(export, row))
    with (export/row["details"]).open("rb") as stream:
        items = [item for line in stream for item in json.loads(line)["items"]]
    for n, ((part, data), item) in enumerate(zip(records, items, strict=True), 1):
        worker.require(part == f"part{n}" and data == item["value"] and data["page"] == n, "anchor")
    return items, manifest["client"]


def run(mode, folder, export, path):
    worker.require(mode in ("ocr", "prepared", "paddle"), "mode")
    items, client = anchors(export, path)
    worker.ACTIVE.check()
    if mode == "paddle":
        worker.probe()
    folder.mkdir(mode=0o700, parents=True)
    worker.STATS.clear()
    start, before = time.monotonic(), cpu()
    info = worker.inventory(path)
    worker.require(info["pages"] == info["poppler"] == len(items), "inventory")
    for n in range(1, info["pages"]+1):
        result = read(path, n, mode)
        item = items[n-1]
        data = item["value"]
        g = result["geometry"]
        worker.require((data["object"], data["rotate"]) == (g["object"], g["rotate"]), "page identity")
        expected = {" ".join(map(str, r["object"])) for r in data["image_resources"]}
        result["gaps"] = list(info["gaps"])
        if expected != {r["placement"]["image"] for r in result["images"]}:
            result["gaps"].append("different_image_sets")
        if result["native"]["hidden"]:
            result["gaps"].append("hidden_layer")
        if result["images"] and result["native"]["visible"]:
            lines = {}
            for word in result["words"]:
                lines.setdefault((word["block"], word["line"]), []).append(word["text"])
            merged = align(result["native"]["visible"], "\n".join(" ".join(v) for v in lines.values()))
            if merged is None:
                result["gaps"].append("layers_unresolved")
            else:
                result["alignment"] = [vars(line) for line in merged]
        result["anchor"] = item["address"]
        (folder/f"{n}.json").write_bytes(worker.encode(result))
        print(mode, n, result["scores"], result["correction_cw"], len(result["words"]), flush=True)
    record = dict(code=path.stem, sha=worker.sha(path.read_bytes()), mode=mode,
                  client=client, binary=worker.BINARY,
                  profile=dict(worker.ACTIVE.manifest(), psm=6 if mode == "ocr" else 3), pages=info["pages"],
                  seconds=round(time.monotonic()-start, 3), cpu_s=round(cpu()-before, 3),
                  worker_peak_kib=max(r["rss_kib"] for r in worker.STATS),
                  parent_peak_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    (folder/"run.json").write_bytes(worker.encode(record))


if __name__ == "__main__":
    os.umask(0o077)
    with Scratch():
        track_workers()
        root = prepare()
        mode, dest, export = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
        first = root/"estimates/EST-PDF-SCAN-003.pdf"
        if sys.argv[4:] == ["--rest"]:
            for path in sorted([*(root/"common").glob("*.pdf"), *(root/"estimates").glob("*.pdf")]):
                if path != first:
                    run(mode, dest/path.stem, export, path)
        else:
            run(mode, dest, export, first)
