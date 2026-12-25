"""Read-only evaluation of a freshly trained synthetic LSTM on real PDF crops.

ZERO real documents, corpus 03, EXP-2, D15, or revoked candidates ever enter training.
Only aggregate numeric counters are written to the public JSON report.
"""
from collections import Counter
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

from PIL import Image, ImageOps

from adapters.host.projections.tables import decimal
from adapters.wire import require, sha
from benchmarks.corpus import ARCHIVE, documents, scan, unpack
from adapters.ocr.engines.tess_profile import select
from ops.scratch import Scratch
from tools.learning.store import publish

from .benchmark import execute_batch
from .cells import cells, components, evaluate
from .cycle import render
from .isolate import ROOT, WORK, train
from .synthetic import png


EXP2_PATH = ROOT / "experiments/pdf/numbers.json"
VISUAL_PATH = ROOT / "target/18/scan-visual-v1.json"
VISUAL_SHA = "852f9bb779221005665ab4e98d52a3b248ed6ecd63bf492ba316f6aae9009f52"
OUT_ROOT = ROOT / "target/18/learning-eval-real"


def _render_page(pdf_bytes, page_num, dpi, tmp_dir):
    pdf_path = tmp_dir / "src.pdf"
    pdf_path.write_bytes(pdf_bytes)
    prefix = tmp_dir / f"p{page_num}"
    subprocess.run(
        ["pdftoppm", "-png", "-r", str(dpi), "-f", str(page_num), "-l", str(page_num),
         str(pdf_path), str(prefix)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    png_path = next(tmp_dir.glob(f"p{page_num}-*.png"))
    with Image.open(png_path) as im:
        out = im.convert("RGB")
    png_path.unlink()
    return out


def _prepare_exp2(tmp_dir):
    """Render EXP-2 10 real PDF crops (144 DPI, 4x upscale, matching E05 protocol)."""
    labels = json.loads(EXP2_PATH.read_bytes())
    index, files = scan(ARCHIVE, True)
    by_code = {d["code"]: d for d in documents(index)}
    crops, meta = {}, {}
    for code, (rot_cw, box, truth) in sorted(labels.items()):
        doc = by_code[code]
        raw = unpack(files["inputs/" + doc["path"]])
        page = _render_page(raw, 1, 144, tmp_dir)
        if rot_cw:
            page = page.rotate(-rot_cw, expand=True)
        crop = page.crop(tuple(box))
        # Match E05 slot evaluation: 4x upscale with clean white border.
        scaled = crop.resize((crop.width * 4, crop.height * 4), Image.Resampling.LANCZOS)
        padded = ImageOps.expand(scaled, border=16, fill=(255, 255, 255))
        key = f"exp2_{sha(code)[:10]}"
        crops[key + ".png"] = png(padded)
        meta[key] = truth
    return crops, meta


def _prepare_junction(tmp_dir):
    """Render EST-PDF-SCAN-003 pages 3-4 junction boxes (300 DPI upright scaled from 1710x1209)."""
    raw_vis = VISUAL_PATH.read_bytes()
    require(sha(raw_vis) == VISUAL_SHA, "visual control sha mismatch")
    vis = json.loads(raw_vis)
    index, files = scan(ARCHIVE, True)
    doc = next(d for d in documents(index) if d["code"] == "EST-PDF-SCAN-003")
    require(doc["sha"] == vis["source"], "source sha mismatch")
    pdf_bytes = unpack(files["inputs/" + doc["path"]])
    pages = {}
    for n in (3, 4):
        im = _render_page(pdf_bytes, n, 300, tmp_dir)
        pages[n] = im.rotate(-270, expand=True)
    cw, ch = vis["canvas"]
    crops, positives, negatives = {}, {}, []
    for i, region in enumerate(vis["regions"]):
        n, role = region["page"], region["role"]
        if n not in (3, 4) or role == "section":
            continue
        im = pages[n]
        l, t, r, b = region["rect"]
        box = (
            max(0, round(l * im.width / cw)),
            max(0, round(t * im.height / ch)),
            min(im.width, round(r * im.width / cw)),
            min(im.height, round(im.height * b / ch)),
        )
        crop = ImageOps.expand(im.crop(box), border=12, fill=(255, 255, 255))
        key = f"junc_{i:02d}"
        crops[key + ".png"] = png(crop)
        if role == "empty":
            negatives.append(key)
        else:
            positives[key] = dict(role=role, text=region["text"])
    require(len(positives) == 18 and len(negatives) == 6, "unexpected junction counts")
    return crops, positives, negatives


def _score_real_text(truth, observed, *, is_numeric=False):
    obs = " ".join((observed or "").split())
    exp = " ".join(truth.split())
    exact = obs == exp
    comma_ok = ("," in exp) == ("," in obs)
    num_ok = False
    if is_numeric:
        dv = decimal(obs)
        ev = decimal(exp)
        num_ok = dv is not None and ev is not None and dv == ev
    return exact, comma_ok, num_ok


def _score_exp2(meta, answers, baseline):
    c = Counter(total=len(meta), exact=0, decimal=0, comma=0, gained=0, lost=0)
    for key, truth in meta.items():
        obs = answers.get(key)
        exact, comma_ok, num_ok = _score_real_text(truth, obs, is_numeric=True)
        base_exact, _, _ = _score_real_text(truth, baseline.get(key), is_numeric=True)
        c["exact"] += exact
        c["decimal"] += num_ok
        c["comma"] += comma_ok
        c["gained"] += exact and not base_exact
        c["lost"] += base_exact and not exact
    return dict(c)


def _score_junction(positives, negatives, answers, baseline):
    c = Counter(positive=len(positives), exact=0, decimal=0, comma=0, gained=0, lost=0,
                negative=len(negatives), negative_fp=0)
    by_role = {}
    for key, info in positives.items():
        role, truth = info["role"], info["text"]
        obs = answers.get(key)
        is_num = role in ("volume", "volume_total", "base", "current")
        exact, comma_ok, num_ok = _score_real_text(truth, obs, is_numeric=is_num)
        base_exact, _, _ = _score_real_text(truth, baseline.get(key), is_numeric=is_num)
        c["exact"] += exact
        c["decimal"] += num_ok if is_num else 0
        c["comma"] += comma_ok
        c["gained"] += exact and not base_exact
        c["lost"] += base_exact and not exact
        rstat = by_role.setdefault(role, Counter())
        rstat["total"] += 1
        rstat["exact"] += exact
    for key in negatives:
        text = (answers.get(key) or "").strip()
        if text:
            c["negative_fp"] += 1
    return dict(c, by_role={k: dict(v) for k, v in sorted(by_role.items())})


def _make_training_dataset(work_dir, population):
    """Build strictly synthetic 192-row training dataset (zero real docs, zero revoked data)."""
    rows = []
    for epoch in (1, 2):
        rows.extend(cells("train", epoch, population))
    require(len(rows) == 192, "expected 192 synthetic rows")
    for r in rows:
        require(r["address"]["part"] == "cells-18" and r["split"] == "train", "non-synthetic row")
    ds = work_dir / "dataset"
    ds.mkdir(parents=True)
    manifest_rows = []
    for r in rows:
        key = r["address"]["crop_sha"]
        (ds / (key + ".png")).write_bytes(png(r["crop"]))
        manifest_rows.append({
            "split": "train",
            "file": key + ".png",
            "label": r["truth"],
            "target": {"crop_sha": key},
        })
    (ds / "manifest.json").write_text(json.dumps({
        "processor": "tesseract-numbers",
        "purpose": "general",
        "rows": manifest_rows,
    }, ensure_ascii=False))
    return ds, len(manifest_rows)


def run_eval():
    os.umask(0o077)
    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    population = uuid.uuid4().hex
    with Scratch() as scratch_str:
        scratch = Path(scratch_str)
        work = Path(tempfile.mkdtemp(dir=OUT_ROOT, prefix="eval-"))
        print("work:", work, "population:", population, flush=True)

        # 1. Verify base models (never touch revoked candidates!)
        best = select("best")
        e05 = select("e05")
        best.check()
        e05.check()

        # 2. Build fresh synthetic training set & train LSTM in isolated bubblewrap
        dataset, n_train = _make_training_dataset(work, population)
        ckpt = work / "checkpoints" / "numbers"
        ckpt.parent.mkdir(parents=True, exist_ok=True)
        print("training fresh synthetic LSTM on", n_train, "rows...", flush=True)
        train_metrics = train("numbers", dataset, ckpt, best.model("rus").path)
        tuned_sha = sha((ckpt / "numbers.traineddata").read_bytes())
        tuned_int_sha = sha((ckpt / "integer.traineddata").read_bytes())
        require(tuned_sha != best.model("rus").sha, "weights unchanged")

        # 3. Prepare evaluation sets (read-only!)
        synth_cells = list(cells("probe", 0))
        synth_legacy = list(render("probe", 0))
        synth_cell_imgs = publish(
            work / "inputs", "synth_cells",
            {r["address"]["crop_sha"] + ".png": png(r["crop"]) for r in synth_cells},
        )
        synth_legacy_imgs = publish(
            work / "inputs", "synth_legacy",
            {r["address"]["crop_sha"] + ".png": png(r["crop"]) for r in synth_legacy},
        )
        exp2_data, exp2_meta = _prepare_exp2(scratch)
        exp2_imgs = publish(work / "inputs", "exp2", exp2_data)
        junc_data, junc_pos, junc_neg = _prepare_junction(scratch)
        junc_imgs = publish(work / "inputs", "junction", junc_data)

        # 4. Evaluate all 4 profiles in isolated bubblewrap
        profiles = {
            "best": best.model("rus").path,
            "e05": e05.model("rus").path,
            "tuned": ckpt / "numbers.traineddata",
            "tuned_int": ckpt / "integer.traineddata",
        }
        datasets = [
            ("synth_cells", synth_cell_imgs),
            ("synth_legacy", synth_legacy_imgs),
            ("exp2", exp2_imgs),
            ("junction", junc_imgs),
        ]
        answers = {}
        costs = {}
        for pname, mpath in profiles.items():
            answers[pname] = {}
            costs[pname] = {}
            for dname, dfolder in datasets:
                tag = f"{pname}_{dname}"
                print("eval", tag, flush=True)
                ans, met = execute_batch(work, "line", {"reader.traineddata": mpath}, dfolder, tag)
                answers[pname][dname] = ans
                costs[pname][dname] = {
                    k: met[k] for k in ("seconds", "cpu_s", "rss_kib", "p50_ms", "p95_ms") if k in met
                }

        # 5. Aggregate metrics (ZERO raw corpus strings written!)
        summary = {
            "protocol": "learning-real-eval/1",
            "population": population,
            "training_source": "synthetic_cells_18_2_only",
            "training_rows": n_train,
            "real_docs_in_training": 0,
            "revoked_models_used": 0,
            "base_sha": best.model("rus").sha,
            "e05_sha": e05.model("rus").sha,
            "tuned_sha": tuned_sha,
            "tuned_int_sha": tuned_int_sha,
            "train_metrics": {k: train_metrics[k] for k in ("seconds", "cpu_s", "rss_kib") if k in train_metrics},
            "profiles": {},
        }
        for pname in profiles:
            sc_base = answers["best"]["synth_cells"]
            sl_base = answers["best"]["synth_legacy"]
            sc_eval = evaluate(synth_cells, answers[pname]["synth_cells"], sc_base)
            sc_comp = components(synth_cells, answers[pname]["synth_cells"])
            sl_eval = evaluate(synth_legacy, answers[pname]["synth_legacy"], sl_base)
            ex_eval = _score_exp2(exp2_meta, answers[pname]["exp2"], answers["best"]["exp2"])
            jn_eval = _score_junction(junc_pos, junc_neg, answers[pname]["junction"], answers["best"]["junction"])
            summary["profiles"][pname] = {
                "synth_cells": {
                    "correct": sc_eval["correct"], "assigned": sc_eval["assigned"],
                    "whole_cells": sc_eval["whole"], "cells": sc_eval["cells"],
                    "gained": sc_eval["gained"], "lost": sc_eval["lost"],
                    "components": dict(sc_comp),
                },
                "synth_legacy": {
                    "correct": sl_eval["correct"], "assigned": sl_eval["assigned"],
                    "gained": sl_eval["gained"], "lost": sl_eval["lost"],
                },
                "exp2": ex_eval,
                "junction": jn_eval,
                "costs": costs[pname],
            }

        # Honest promotion decision: require real improvement with zero regressions vs best.
        t_ex = summary["profiles"]["tuned"]["exp2"]
        t_jn = summary["profiles"]["junction"] if False else summary["profiles"]["tuned"]["junction"]
        ti_ex = summary["profiles"]["tuned_int"]["exp2"]
        ti_jn = summary["profiles"]["tuned_int"]["junction"]
        real_gain = (t_ex["gained"] - t_ex["lost"]) + (t_jn["gained"] - t_jn["lost"])
        real_lost = t_ex["lost"] + t_jn["lost"] + t_jn["negative_fp"]
        summary["decision"] = {
            "active_profile": "best",
            "tuned_net_real_gain": real_gain,
            "tuned_real_regressions": real_lost,
            "tuned_int_net_real_gain": (ti_ex["gained"] - ti_ex["lost"]) + (ti_jn["gained"] - ti_jn["lost"]),
            "tuned_int_real_regressions": ti_ex["lost"] + ti_jn["lost"] + ti_jn["negative_fp"],
            "promotion": "keep_best_until_d15" if (real_gain <= 0 or real_lost > 0) else "candidate_needs_d15",
        }
        out_path = ROOT / "target/reports/learning-real-eval.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
        print("PASS", out_path, sha(out_path.read_bytes()), flush=True)
        return summary


if __name__ == "__main__":
    run_eval()
