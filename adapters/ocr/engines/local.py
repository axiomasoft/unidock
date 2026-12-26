"""Private operator socket for the trial build. One authorized original, one page per request."""
from collections import defaultdict
from contextlib import contextmanager
import copy
import json
import math
import os
from pathlib import Path
import socket
import struct
import subprocess
import threading
import time

from adapters.ocr.geometry.color import run_branch_a, run_branch_b
from adapters.ocr.geometry.dag import Affine2D, GAP_TRANSFORM_INVALID
from adapters.ocr.geometry.remap import fused_remap_single_pass
from adapters.ocr.geometry.skew import GAP_ORIENTATION_AMBIGUOUS
from adapters.ocr.layout import grid, ruled
from adapters.ocr.cascade import retry
from adapters.ocr.layout.align import align
from adapters.ocr.cascade.confidence import arithmetic_by_cell, cell_confidence, region_confidence
from adapters.ocr.layout.geometry import bounds, corners, decimals, device, transform, turn
from adapters.ocr.layout.page import (
    ROOT,
    RenderFailedError,
    STATUS_EMPTY_RENDER,
    STATUS_NATIVE_ONLY,
    STATUS_OCR_EMPTY,
    STATUS_OK,
    STATUS_RENDER_FAILED,
    chain,
    clockwise,
    inverse,
    pt,
    read,
    worker,
)
from ops.scratch import Scratch

LOCK = Path(__file__).resolve().parents[3] / "engines/ocr/method.lock"
FRAME = 1 << 20
MAX_RESPONSE_BYTES = 32 << 20
MAX_PAGE_ROWS = 65_536
MAX_RECORD_BYTES = 262_144
MAX_TABLE_CELLS = 50_000
DEFAULT_MAX_OCR_PAGES = 32
HARD_MAX_OCR_PAGES = 100_000


def max_ocr_pages():
    raw = os.environ.get("FS_OCR_MAX_PAGES")
    if raw is None:
        return DEFAULT_MAX_OCR_PAGES
    value = int(raw)
    worker.require(1 <= value <= HARD_MAX_OCR_PAGES, "max_pages")
    return value


def verify():
    for root, lock in ((ROOT, LOCK), (worker.WORK, worker.ENGINE/"control.lock")):
        for line in lock.read_text().splitlines():
            digest, name = line.split()
            worker.require(worker.sha((root/name).read_bytes()) == digest, "profile mismatch")
    worker.require(worker.ACTIVE.name == "best", "unregistered model")
    worker.ACTIVE.check()
    return worker.sha(LOCK.read_bytes())


def points(poly):
    from adapters.ocr.layout.tiling import to_pdf_mpt

    worker.require(
        3 <= len(poly) <= 64 and all(math.isfinite(x) for p in poly for x in p),
        "coordinate",
    )
    return [[to_pdf_mpt(x) for x in p] for p in poly]


def _interior_ink_pixels(fixed, cell, xs, ys):
    cl, ct, cr, cb = (int(v) for v in cell["box"])
    ins = max(4, min(8, int(min(cr - cl, cb - ct) * 0.12)))
    if cr - cl <= 2 * ins or cb - ct <= 2 * ins:
        return None
    x0, y0, x1, y1 = cl + ins, ct + ins, cr - ins, cb - ins
    cw, ch = x1 - x0, y1 - y0
    r0, r1 = cell["rows"]
    c0, c1 = cell["columns"]
    skip_y = {y - y0 for ry in ys[r0 + 1 : r1] for y in range(int(ry) - 2, int(ry) + 3) if y0 <= y < y1}
    skip_x = {x - x0 for cx in xs[c0 + 1 : c1] for x in range(int(cx) - 2, int(cx) + 3) if x0 <= x < x1}
    raw = fixed.crop((x0, y0, x1, y1)).convert("L").tobytes()
    row_dark = [sum(1 for x in range(cw) if raw[y * cw + x] < 160) for y in range(ch)]
    col_dark = [sum(1 for y in range(ch) if raw[y * cw + x] < 160) for x in range(cw)]
    if cw >= 28:
        skip_y.update(y for y, d in enumerate(row_dark) if d >= cw * 0.75)
    if ch >= 28:
        skip_x.update(x for x, d in enumerate(col_dark) if d >= ch * 0.75)
    return sum(
        1 for y in range(ch) if y not in skip_y
        for x in range(cw) if x not in skip_x and raw[y * cw + x] < 160
    )


def table(path, n, primary, readings, rows, *, rectified_img=None):
    dpi = primary["dpi"]
    q_cw = primary["correction_cw"] or 0
    if rectified_img is not None:
        fixed = rectified_img
        angle = float(primary.get("skew_deg") or 0.0)
        back = primary["inverse"]
    else:
        raw_rgb = worker.rasterize(path, n, dpi)
        branch_a = run_branch_a(raw_rgb)
        branch_b = run_branch_b(raw_rgb, branch_a)
        # Match page.py SO(2) order exactly: deskew -> quadrant, single-pass fused remap.
        angle = grid.skew(branch_b.ocr_gray)
        deskew_m = turn(-angle, raw_rgb.size, raw_rgb.size) if angle else (1, 0, 0, 1, 0, 0)
        quad_m = clockwise(raw_rgb.size, q_cw)
        w, h = raw_rgb.size
        out_size = (h, w) if q_cw in (90, 270) else (w, h)
        fused_m = chain(deskew_m, quad_m)
        fixed = (
            fused_remap_single_pass(branch_b.ocr_gray, Affine2D(fused_m), out_size, fill=255)
            if (q_cw or angle)
            else branch_b.ocr_gray
        )
        if primary.get("geometry") is not None:
            _, matrix = device(primary["geometry"], dpi)
            back = inverse(chain(matrix, fused_m))
        else:
            back = primary["inverse"]
    forward = inverse(back)
    raw_hits = [
        (row, bounds([pt(forward, p) for p in w["pdf_pt"]]), w["text"])
        for words in readings.values()
        for row, w in words
        if w["text"].strip()
    ]
    tables = ruled.detect_multi(fixed, tokens=raw_hits, dpi=dpi)
    if not tables:
        return []
    out_all = []
    total_cells = 0
    for xs, ys, cells, diag in tables:
        if diag.get("degraded_grid") and "degraded_grid" not in rows[0]["gaps"]:
            rows[0]["gaps"].append("degraded_grid")
        total_cells += len(cells)
        worker.require(total_cells <= MAX_TABLE_CELLS, "table limit")
        for mode, words in readings.items():
            hits = [(row, bounds([pt(forward, p) for p in w["pdf_pt"]]), w["text"])
                    for row, w in words if w["text"].strip()]
            ruled.assign(cells, hits, mode)
        for cell in cells:
            cell["kind"] = "cell"
            dark = _interior_ink_pixels(fixed, cell, xs, ys)
            if dark is not None and dark < 16:
                cell["readings"].clear()
            cell["pdf_mpt"] = points([pt(back, p) for p in corners(cell["box"])])
            ruled.compare(cell)

        def layout(group, _xs=xs, _ys=ys):
            return [dict(kind="table", x=_xs, y=_ys, inverse=decimals(back), deskew_ccw=str(angle),
                         **ruled.structure(group, len(_xs)-1), products=ruled.products(group)), *group]

        # Retry only bounded, nonempty crops for single-table pages; keep initial layer on error.
        initial = layout(cells)
        if len(tables) == 1:
            try:
                extra = []
                revised = copy.deepcopy(cells)
                for i in retry.disputed(fixed, revised, 16):
                    cell = revised[i]
                    cell["attempts"] = {}
                    for mode in ("cell_block", "cell_line"):
                        words = []
                        meta = retry.local(fixed, cell, back, None, mode, words, dpi=dpi,
                                           offset=len(rows)+len(out_all)+len(extra)+1)
                        meta["crop_to_deskew"] = decimals(meta["crop_to_deskew"])
                        cell["attempts"][mode] = meta
                        for word in words:
                            extra.append(dict(kind="word", profile=mode, px=word["quad"], text=word["text"],
                                              pdf_mpt=points(word["pdf_pt"]), confidence=str(word["confidence"])))
                    ruled.compare(cell)
                proposed = extra + layout(revised)
                if fits(rows + out_all + proposed):
                    out_all.extend(proposed)
                    continue
                rows[0]["gaps"].append("retry_limit")
            except Exception:
                rows[0]["gaps"].append("retry_unavailable")
        out_all.extend(initial)
    return out_all


def fits(rows):
    return (
        len(rows) <= MAX_PAGE_ROWS
        and all(len(worker.encode(row)) <= MAX_RECORD_BYTES for row in rows)
        and len(worker.encode(rows)) < MAX_RESPONSE_BYTES - 32768
    )


def _minimal_region(request, gaps, status):
    return dict(
        kind="region",
        status=status,
        object=request["object"],
        rotate=request["rotate"],
        crop=["0", "0", "0", "0"],
        unit="1",
        glyphs=0,
        profiles={},
        gaps=gaps,
        engine=worker.BINARY,
        weights=worker.ACTIVE.model("rus").sha,
    )


def observe(path, request):
    n = request["page"]
    info = worker.inventory(path)
    worker.require(1 <= n <= info["pages"] == info.get("renderer", info.get("poppler")), "page count")
    gaps = list(info["gaps"])
    region = dict(kind="region", gaps=gaps, profiles={}, engine=worker.BINARY,
                  weights=worker.ACTIVE.model("rus").sha)
    rows = [region]
    readings = {}
    try:
        preview = worker.render(path, n, 72)
    except (ValueError, RuntimeError, OSError, TimeoutError, subprocess.TimeoutExpired):
        gaps.append("render_failed")
        return [_minimal_region(request, gaps, STATUS_RENDER_FAILED)]
    if "operators" in request and isinstance(preview[0], dict):
        preview[0]["operators"] = request["operators"]
    if "volume_consensus_cw" in request and isinstance(preview[0], dict):
        preview[0]["volume_consensus_cw"] = request["volume_consensus_cw"]
    primary = None
    primary_rectified = None
    saw_render_failed = False
    for mode in ("prepared", "ocr"):
        try:
            if (
                mode == "ocr"
                and primary is not None
                and primary.get("correction_cw") is not None
                and isinstance(preview[0], dict)
                and "volume_consensus_cw" not in preview[0]
            ):
                preview[0]["volume_consensus_cw"] = primary["correction_cw"]
            page = read(path, n, mode, preview)
        except RenderFailedError:
            saw_render_failed = True
            gaps.append(mode + "_render_failed")
            continue
        except (ValueError, RuntimeError, OSError, TimeoutError, subprocess.TimeoutExpired):
            gaps.append(mode+"_unavailable")
            continue
        g = page["geometry"]
        worker.require(g["object"] == request["object"] and g["rotate"] == request["rotate"], "identity")
        native = page["native"]
        if primary is None:
            primary_rectified = page.pop("_rectified_img", None)
            primary = page
            region.update(object=g["object"], rotate=g["rotate"], crop=[str(x) for x in g["crop"]],
                          unit=str(g["unit"]), glyphs=len(native["glyphs"]))
            if native["hidden"]:
                gaps.append("hidden_layer")
            if page.get("suspicious_text_layer") and "suspicious_text_layer" not in gaps:
                gaps.append("suspicious_text_layer")
            for layer in ("visible", "hidden"):
                for i, text in enumerate(native[layer].splitlines()):
                    if text:
                        rows.append(dict(kind="native", layer=layer, number=i+1, text=text))
            resources = {" ".join(map(str, pair)) for pair in request["images"]}
            if resources != {r["placement"]["image"] for r in page["images"]}:
                gaps.append("different_image_sets")
            for hit in page["images"]:
                p = hit["placement"]
                item = dict(kind="placement", image=p["image"], ordinal=hit["ordinal"],
                            size=[hit["info"]["width"], hit["info"]["height"]])
                try:
                    steps = transform(preview[0], 72, None, hit)["placement"]
                    forward = chain(*(tuple(map(float, s["forward"])) for s in steps))
                    item["pdf_to_image"] = decimals(inverse(forward))
                    item["pdf_mpt"] = points([pt(forward, xy) for xy in corners((0, 0, *item["size"]))])
                except Exception:
                    gaps.append("placement_unresolved")
                rows.append(item)
        if page["inverse"] is None:
            break
        if page["correction_cw"] is None:
            gaps.append(GAP_ORIENTATION_AMBIGUOUS)
        if isinstance(page.get("transform_dag"), dict):
            rt = page["transform_dag"].get("roundtrip") or {}
            if rt.get("valid") is False and GAP_TRANSFORM_INVALID not in gaps:
                gaps.append(GAP_TRANSFORM_INVALID)
        else:
            page.pop("_rectified_img", None)
        if mode == "prepared":
            seal_inv = page.get("page_inverse") or page.get("inverse")
            for seal in page.get("seal_candidates") or ():
                sx0, sy0, sx1, sy1 = seal.bbox
                if seal_inv is not None:
                    seal_pts = [pt(seal_inv, p) for p in corners((sx0, sy0, sx1, sy1))]
                    rows.append(
                        dict(
                            kind="seal",
                            pdf_mpt=points(seal_pts),
                            chromatic_ratio=round(float(seal.chromatic_ratio), 6),
                            confidence=round(float(seal.confidence), 4),
                        )
                    )
        region["profiles"][mode] = dict(dpi=page["dpi"], correction=page["correction_cw"],
                                         inverse=decimals(page["inverse"]), psm=3 if mode=="prepared" else 6)
        first = len(rows)
        words = readings[mode] = []
        lines = defaultdict(list)
        for word in page["words"]:
            if not word["text"].strip():
                continue
            row = len(rows)+1
            rows.append(dict(kind="word", profile=mode, text=word["text"], px=word["quad"],
                             confidence=str(word["confidence"]), pdf_mpt=points(word["pdf_pt"])))
            lines[word["block"], word["paragraph"], word["line"]].append(row)
            words.append((row, word))
        for (block, paragraph, line), ids in lines.items():
            rows.append(dict(kind="line", profile=mode, block=block, paragraph=paragraph, line=line, words=ids))
        if not fits(rows):
            del rows[first:]
            del readings[mode], region["profiles"][mode]
            gaps.append(mode+"_limit")
            continue
        if native["visible"] and page["images"]:
            text = "\n".join(" ".join(rows[i-1]["text"] for i in ids) for ids in lines.values())
            if align(native["visible"], text) is None:
                gaps.append(mode+"_layers_unresolved")
    if primary is None and saw_render_failed:
        gaps.append("render_failed")
        return [_minimal_region(request, gaps, STATUS_RENDER_FAILED)]
    worker.require(primary is not None, "no engine")
    primary_status = primary.get("status", STATUS_OK)
    if primary_status == STATUS_EMPTY_RENDER:
        region["status"] = STATUS_EMPTY_RENDER
        gaps.append("empty_render")
    elif primary_status == STATUS_NATIVE_ONLY:
        region["status"] = STATUS_NATIVE_ONLY
    elif not any(readings.values()):
        region["status"] = STATUS_OCR_EMPTY
        gaps.append("ocr_empty")
    else:
        region["status"] = STATUS_OK
    # Keep both originals even if table processing fails or is too large.
    if "prepared" in readings and primary["correction_cw"] is not None:
        try:
            extra = table(path, n, primary, readings, rows, rectified_img=primary_rectified)
            if fits(rows+extra):
                for mode in {w["profile"] for w in extra if w["kind"] == "word"}:
                    region["profiles"][mode] = dict(correction=primary["correction_cw"], basis="cell_attempt")
                rows.extend(extra)
            else:
                gaps.append("table_limit")
        except Exception:
            gaps.append("table_unavailable")
    word_confs = {}
    for idx, rec in enumerate(rows, 1):
        if rec.get("kind") == "word":
            try:
                word_confs[idx] = float(rec["confidence"])
            except (KeyError, TypeError, ValueError):
                pass
    arith = arithmetic_by_cell(rows)
    cell_idx = 0
    for rec in rows:
        if rec.get("kind") == "cell":
            confs = [
                word_confs[w_id]
                for reading in (rec.get("readings") or {}).values()
                for w_id in (reading.get("words") or ())
                if w_id in word_confs
            ]
            rec["confidence"] = cell_confidence(
                rec, confs or None, arithmetic_status=arith.get(cell_idx)
            ).score
            cell_idx += 1
    summary = region_confidence(rows)
    region["uncertainty_summary"] = summary
    region["confidence"] = summary["page_confidence"]
    return rows


def handle(sock, method, stats):
    sock.settimeout(4)
    sock.sendall(bytes.fromhex(method))
    with sock.makefile("rb") as stream:
        size, = struct.unpack(">I", stream.read(4))
        worker.require(0 < size <= 32768, "request")
        request = json.loads(stream.read(size), object_pairs_hook=worker.unique)
        worker.require(request["method"] == method and request["v"] == 1
                       and 0 < request["bytes"] <= worker.PDF_INPUT_LIMIT
                       and 1 <= request["page"] <= max_ocr_pages(), "method")
        start = time.monotonic()
        worker.STATS.clear()
        with Scratch() as tmp:
            path = Path(tmp)/"source.pdf"
            worker.stream_pdf_to_path(stream, request["bytes"], path, request["sha"])
            rows = observe(path, request)
        frame = worker.encode(dict(request=request, records=rows))
        worker.require(len(frame) <= MAX_RESPONSE_BYTES, "response")
        if request.get("chunked"):
            for offset in range(0, len(frame), FRAME):
                chunk = frame[offset:offset + FRAME]
                sock.sendall(struct.pack(">I", len(chunk)) + chunk)
            sock.sendall(struct.pack(">I", 0))
        else:
            sock.sendall(struct.pack(">I", len(frame)) + frame)
        stats.append(dict(page=request["page"], seconds=round(time.monotonic()-start, 3),
                          bytes=len(frame), records=len(rows),
                          engine_cpu_s=sum(w.get("cpu_s", 0) for w in worker.STATS),
                          peak_kib=max((w["rss_kib"] for w in worker.STATS), default=0)))


@contextmanager
def serve(path):
    method = verify()
    stop = threading.Event()
    stats = []
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(path))
        # The socket alone is bind-mounted. Its parent is private (0700).
        os.chmod(path, 0o666)
        server.listen(1)
        server.settimeout(.2)

        def loop():
            while not stop.is_set():
                try:
                    sock, _ = server.accept()
                except TimeoutError:
                    continue
                with sock:
                    try:
                        _, uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                        worker.require(uid == 33, "peer")
                        handle(sock, method, stats)
                    except Exception as error:
                        stats.append(dict(error=type(error).__name__))

        thread = threading.Thread(target=loop)
        thread.start()
        try:
            yield stats
        finally:
            stop.set()
            thread.join()
