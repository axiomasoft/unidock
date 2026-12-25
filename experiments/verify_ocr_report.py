"""Recompute the paired score from D18 evidence and pixel bounds, outside OCR."""
import argparse
from io import BytesIO
import json
from pathlib import Path
import re

from jsonschema import Draft202012Validator
from PIL import Image, ImageOps

from benchmarks.corpus import ROOT, check

from adapters.wire import sha
from experiments.ocr.method import method
from experiments.ocr.synthetic import LINES, REGIONS, fixture

OUT = ROOT / "target/reports/ocr"
BASELINE = ROOT / "benchmarks/baseline/regression.json"
ADDRESS = Draft202012Validator(json.loads((ROOT/"schemas/v1/address.json").read_bytes()))
FAULTS = dict(stale="stale_grant", restored_rows=16, active_profile="profile_revoked",
              restored_profile="profile_revoked", reused_epoch="stale_grant",
              active_parent="authority_unavailable", lag=["authority_unavailable"]*2,
              source_epoch=2, parent="source_denied")


def polygon(box):
    x, y, r, b = box
    return [dict(x=u*1000000, y=v*1000000) for u, v in [(x, y), (r, y), (r, b), (x, b)]]


def iou(a, b):
    x, y, r, t = a
    u, v, s, z = b
    shared = max(0, min(r, s)-max(x, u))*max(0, min(t, z)-max(y, v))
    return shared / ((r-x)*(t-y)+(s-u)*(z-v)-shared)


def score(profile, page):
    correct = issued = elapsed = peak = 0
    cell = profile["cell"]
    ADDRESS.validate(cell)
    check(cell["selector"] == {"cell":"A1"} and cell["part"] == "sheet1" and cell["ref"] == "row1", "cell")
    for row, rect, text in zip(profile["rows"], REGIONS, LINES, strict=True):
        x, y, r, b = rect
        crop = page.crop(rect)
        transform = dict(unit="px", page_size=list(page.size), crop=rect,
                         page_to_crop=[1, 0, 0, 1, -x, -y], crop_to_page=[1, 0, 0, 1, x, y])
        selector = dict(layer="png", page=1, polygon=polygon(rect), transform=sha(transform))
        check(row["target"] == dict(address=dict(cell, selector=selector), transform=transform,
                                    pixels=sha(crop.tobytes())), "region or transform")
        check(row["confirmed"] is False, "confirmation")
        stats = row["resources"]
        check(stats["op"] == "tesseract" and stats["exit"] == 0 and 0 < stats["rss_kib"] <= 262144
              and 0 < stats["us"] <= 35000000, "limits")
        elapsed += stats["us"]
        peak = max(peak, stats["rss_kib"])
        ink = ImageOps.invert(crop.convert("L")).getbbox()
        check(bool(ink) == bool(text), "ink reference")
        words = row["observation"]
        if not words:
            check(row["reason"] == "no_words" and row["value"] is row["address"] is None, "silent gap")
            continue
        issued += 1
        check(row["reason"] == "review_required" and row["value"] == " ".join(w["text"] for w in words),
              "lexeme")
        for word in words:
            check(len(word["quad"]) == 4 and 0 <= word["confidence"] <= 100, "word")
        points = [p for w in words for p in w["quad"]]
        xs, ys = zip(*points)
        box = min(xs), min(ys), max(xs), max(ys)
        check(0 <= box[0] < box[2] <= r-x and 0 <= box[1] < box[3] <= b-y, "outside")
        full = polygon([box[0]+x, box[1]+y, box[2]+x, box[3]+y])
        ADDRESS.validate(row["address"])
        check(row["address"] == dict(cell, selector=dict(selector, polygon=full)), "word address")
        correct += bool(ink and row["value"] == text and iou(ink, box) >= .65)
    return dict(targets=len(LINES), covered=issued, joint=correct, wrong=issued-correct,
                remaining=len(LINES)-issued, confirmed=0, worker_us=elapsed, peak_kib=peak)


def compare(profiles):
    a, b = profiles
    check(a["cell"]["space"] == b["cell"]["space"] and a["cell"]["rev"] != b["cell"]["rev"]
          and a["cell"]["snap"] != b["cell"]["snap"], "independent paths")
    diff = dict(values=[], boxes=[], observations=[])
    for i, (left, right) in enumerate(zip(a["rows"], b["rows"], strict=True), 1):
        for key, field in [("values", "value"), ("observations", "observation")]:
            if left[field] != right[field]:
                diff[key].append(i)
        if (left["address"] or {}).get("selector") != (right["address"] or {}).get("selector"):
            diff["boxes"].append(i)
    return diff


def verify(summary):
    data, png = fixture()
    base_path = OUT.parent / "hybrid/hybrid.json"
    base = json.loads((base_path if base_path.is_file() else BASELINE).read_bytes())
    check(summary["protocol"] == "ocr/14" and summary["images"] == base["images"] and
          summary["restored"] == summary["project"]+"copy" and summary["calls"] == 0, "control")
    check(summary["original"] == sha(data) and summary["png"] == sha(png), "fixture")
    check(summary["faults"] == FAULTS and summary["rollback_epochs"] == [1, 3, 4], "recovery")
    for name in ("report_sha256", "independent", "rollback_sha"):
        check(re.fullmatch("[a-f0-9]{64}", summary[name]), "digest")
    profiles = summary["profiles"]
    for row, binding, name, epoch in zip(profiles, ["local", "host"], ["e05", "best"], [2, 3], strict=True):
        check(row["method"] == method(name) and row["profile_sha"] == sha(method(name))
              and row["binding"] == binding and row["epoch"] == epoch and row["layers"] == ["png"]
              and row["expires"] > 0 and row["training"] is False and row["route"] == "explicit_regions",
              "profile")
        check(all(re.fullmatch("[a-f0-9]{64}", row[k]) for k in ("source_sha", "job")), "source digest")
        result_sha = sha(dict(state="review", job=row["job"], rows=row["rows"]))
        check(result_sha == row["result_sha"] and (binding != "local" or result_sha == summary["independent"]),
              "result replay")
        result = score(row, Image.open(BytesIO(png)))
        check(row["score"] == result and result["joint"] == result["covered"] == 7, "joint score")
    check(compare(profiles) == summary["differences"], "differences")
    protocol = json.loads((ROOT/"tools/eval/protocol.json").read_bytes())
    check(summary["d15"] == dict(protocol=sha(protocol), missing=protocol["strata"],
                                independent_labels=0, arbitrations=0, release=False), "D15")


def stable(pair):
    return [{k: v for k, v in row.items() if k != "resources"} for row in pair["result"]["rows"]]


def summarize(path):
    raw = json.loads(path.read_bytes())
    data, png = fixture()
    summary = {k: raw[k] for k in ("protocol", "project", "images", "restored", "faults", "independent", "calls")}
    profiles = []
    left, right = raw["paired"]
    old, back = raw["rollback"]
    for pair in (left, right, old, back):
        job, result = pair["job"], pair["result"]
        grant = job["grant"]
        src = grant["source"]
        receipt = src["receipt"]
        check(receipt["state"] == "accepted" and receipt["rev"] == src["cell"]["rev"]
              and src["original"] == sha(data) and src["png"] == sha(png)
              and bool(src["origin"]) == (grant["binding"] == "host"), "source")
        check(result["job"] == sha(job) and result["state"] == "review"
              and [r["target"] for r in result["rows"]] == grant["targets"], "binding")
        if pair is left or pair is right:
            profile = {k: v for k, v in grant.items() if k not in ("source", "targets")}
            profile.update(epoch=job["epoch"], cell=src["cell"], source_sha=sha(src),
                           job=result["job"], rows=result["rows"], result_sha=sha(result))
            profile["score"] = score(profile, Image.open(BytesIO(png)))
            profiles.append(profile)
    a, b = (p["job"]["grant"] for p in (left, right))
    previous = old["job"]["grant"]
    check(a["source"]["value_sha"] == b["source"]["value_sha"] and
          raw["independent"] == sha(left["result"]) and previous == back["job"]["grant"]
          and previous == dict(b, method=a["method"], profile_sha=a["profile_sha"], targets=b["targets"][:2])
          and stable(old) == stable(back), "rollback")
    check(raw["gaps"] == [[sha(old["job"]), "issue", "stale_grant"],
                          [sha(dict(right["job"], repeat=1)), "work", "profile_revoked"],
                          [sha(right["job"]), "issue", "profile_revoked"],
                          [sha(dict(back["job"], repeat=1)), "work", "authority_unavailable"],
                          [sha(back["job"]), "issue", "authority_unavailable"],
                          [sha(left["job"]), "issue", "authority_unavailable"],
                          [sha(back["job"]), "issue", "source_denied"]], "denial log")
    protocol = json.loads((ROOT/"tools/eval/protocol.json").read_bytes())
    summary.update(original=sha(data), png=sha(png), report_sha256=sha(path.read_bytes()),
                   profiles=profiles, differences=compare(profiles), rollback_sha=sha(stable(old)),
                   rollback_epochs=[p["job"]["epoch"] for p in (old, right, back)],
                   d15=dict(protocol=sha(protocol), missing=protocol["strata"],
                            independent_labels=0, arbitrations=0, release=False))
    verify(summary)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summarize", type=Path)
    args = parser.parse_args()
    if args.summarize:
        print(json.dumps(summarize(args.summarize), ensure_ascii=False, indent=2))
    else:
        verify(json.loads((OUT/"ocr.json").read_bytes()))
        ref_path = OUT.parent / "hybrid/regression.json"
        if ref_path.is_file():
            reference = json.loads(ref_path.read_bytes())[-1]
        else:
            reference = json.loads(BASELINE.read_bytes())["regression"]
        before, after = json.loads((OUT/"regression.json").read_bytes())
        check(before["report_sha256"] != after["report_sha256"], "same run")
        for run in (before, after):
            check(all(run[k] == v for k, v in reference.items() if k not in ("report_sha256", "passes")),
                  "regression")
        print("PASS ocr/14, 8 paired targets, rollback, revocation, regression")
