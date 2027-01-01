"""Audit private ruled-table hypotheses. Publish only aggregate evidence and counts."""

import hashlib
import json
import math
import sys
from collections import Counter
from pathlib import Path

from benchmarks.corpus import check
from tools.progress import unique


def read(path):
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def verify_points(item, page):
    # Independent forward check against the placement footprint. Applicable
    # only to single, axis-aligned full-page scans.
    image = page["image"]
    width, height = image["info"]["width"], image["info"]["height"]
    (left, t), (r, y), (x, b), (a, v) = image["placement"]["quad"]
    crop = page.get("geometry", {}).get("crop")
    page_height = float(crop[3]) if crop and len(crop) == 4 else float(max(t, b))
    check(left == a < r == x and t == y < b == v and page["correction_cw"] in (0, 90, 180, 270), "orientation")
    check(len(item["image_px"]) == len(item["pdf_pt"]) == 4, "polygon")
    for (u, w), (px, py) in zip(item["image_px"], item["pdf_pt"], strict=False):
        expected = (left + (r - left) * u / width, page_height - (t + (b - t) * w / height))
        check(math.dist(expected, (px, py)) <= 0.001, "forward to page")
        check(-1 <= u <= width + 1 and -1 <= w <= height + 1, "image bounds")


def summarize(page, old, baseline):
    n = page["page"]
    cells = page["cells"]
    x, y = page["x"], page["y"]
    check(sorted(set(x)) == x and sorted(set(y)) == y, "grid order")
    counts = Counter(
        pages=1,
        cells=len(cells),
        columns_indexed=int(page["column_index_row"] is not None),
        previous=int(page["previous"] is not None),
        groups=len(page["row_groups"]),
        old_assigned=old["words"] - old["unassigned"],
        old_cells=old["cells"],
        angles_agree=int(page["correction_cw"] == page["independent_cw"]),
    )
    used: set[tuple[int, int]] = set()
    seen: dict[str, set[int]] = {mode: set() for mode in page["words"]}
    for c in cells:
        top, bottom = c["rows"]
        first, end = c["columns"]
        check(0 <= top < bottom < len(y) and 0 <= first < end < len(x), "cell range")
        check(c["box"] == [x[first], y[top], x[end], y[bottom]], "cell box")
        verify_points(c, page)
        area = {(i, j) for i in range(top, bottom) for j in range(first, end)}
        check(not used.intersection(area), "overlap")
        used.update(area)
        counts["vertical_spans"] += bottom - top > 1
        counts["horizontal_spans"] += end - first > 1
        counts["retried"] += bool(c["attempts"])
        counts["conflicts"] += c["conflict"]
        for attempt in c["attempts"].values():
            counts["retry_" + attempt["status"]] += 1
        for mode, reading in c["readings"].items():
            for idx in reading["words"]:
                check(type(idx) is int and 0 <= idx < len(page["words"][mode]), "word index")
                check(idx not in seen[mode], "duplicate assignment")
                seen[mode].add(idx)
                if mode == "deskew":
                    word = page["words"][mode][idx]
                    left, t, r, b = c["box"]
                    counts["strict_assigned"] += all(left <= u <= r and t <= v <= b for u, v in word["quad"])
        if page["column_index_row"] is None or top <= page["column_index_row"]:
            continue
        counts["numeric_cells"] += any("value" in r for r in c["readings"].values())
        counts["multiline_cells"] += any("\n" in r["text"] for r in c["readings"].values())
        modes = next((set(m) for m in c["alternatives"] if "paddle" in m), set())
        if len(modes) >= 2 and "value" in c["readings"]["paddle"]:
            counts["number_agreement"] += 1
            if modes & {"prepared", "deskew"}:
                counts["number_agreement_before"] += 1
            else:
                counts["number_agreement_gained"] += 1
    for mode, words in page["words"].items():
        unused = page["unused"].get(mode, [])
        check(all(type(i) is int for i in unused), "unused word index")
        check(sorted([*seen[mode], *unused]) == list(range(len(words))), "word coverage")
        counts[mode + "_assigned"] = len(seen[mode])
        counts[mode + "_words"] = len(words)
        counts[mode + "_unused_blank"] = sum(not words[i]["text"].strip() for i in unused)
        for word in words:
            verify_points(word, page)
    check(old["words"] == counts["deskew_words"] and old["page"] == n, "same inputs")
    previous = {i for c in baseline["cells"] for i in c["words"]}
    check(
        all(type(i) is int and 0 <= i < len(baseline["words"]) for i in previous)
        and len(previous) == counts["old_assigned"]
        and baseline["anchor"] == page["anchor"]
        and baseline["words"] == [{k: v for k, v in w.items() if k != "image_px"} for w in page["words"]["deskew"]],
        "same deskew words",
    )
    lost = previous - seen["deskew"]
    counts["gained"] = len(seen["deskew"] - previous)
    counts["lost"] = len(lost)
    counts["lost_alphanumeric"] = sum(any(ch.isalnum() for ch in baseline["words"][i]["text"]) for i in lost)
    for test in page["products"]:
        indices = test["cells"]
        check(indices and all(type(i) is int and 0 <= i < len(cells) for i in indices), "product cell index")
        if page["column_index_row"] is not None and cells[indices[0]]["rows"][0] > page["column_index_row"]:
            counts["product_" + test["status"]] += 1
    return counts


def audit(folder, angles, old_folder, baseline_path=None):
    run = read(folder / "run.json")
    votes = read(angles)
    check(run["binary"] == votes["binary"] and run["source_sha"] == votes["source_sha"], "source")
    base_file = Path(baseline_path) if baseline_path is not None else Path("target/reports/tables.json")
    baseline = read(base_file)["pages"]
    check(len(run["pages"]) == len(votes["pages"]) == len(baseline), "page count mismatch")
    pages = []
    totals: Counter[str] = Counter()
    prior = None
    for n, (old, vote) in enumerate(zip(baseline, votes["pages"], strict=False), 1):
        content = folder / f"{n}.json"
        check(hashlib.sha256(content.read_bytes()).hexdigest() == run["pages"][str(n)], "page digest")
        page = read(content)
        check(page["source_sha"] == run["source_sha"] and page["v"] == 1, "page provenance")
        check(
            page["page"] == vote["page"] == n and page["independent_cw"] == vote["correction_cw"], "orientation sample"
        )
        check(page["previous"] is None or page["previous"] == prior, "continuity")
        prior = page["anchor"]
        counts = summarize(page, old, read(old_folder / f"{n}.json"))
        totals.update(counts)
        pages.append(dict(page=n, **counts))

    def resources(data):
        return {k: data[k] for k in ("seconds", "cpu_s", "parent_peak_kib", "worker_peak_kib")}

    return dict(
        v=1,
        code=run.get("code", "unknown"),
        scope="offline_hypotheses",
        external_calls=0,
        angle_resources=resources(votes),
        grid_and_retry_resources=resources(run),
        private_bytes=sum(f.stat().st_size for f in folder.glob("*.json")) + angles.stat().st_size,
        totals=totals,
        pages=pages,
    )


if __name__ == "__main__":
    print(json.dumps(audit(*map(Path, sys.argv[1:])), indent=2, sort_keys=True))
