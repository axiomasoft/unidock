"""Evaluator only. Reconstruct BIFF8 labels directly from the authenticated stream."""

import hashlib
import json
import struct
from collections import Counter
from pathlib import Path
from typing import TypedDict

import olefile

from benchmarks.corpus import check, documents, encode, sha
from benchmarks.corpus.score import column


class _Sheet(TypedDict):
    name: str
    offset: int
    date1904: bool
    merge_spans: list[list[int]]
    visibility: str


def u16(b, at=0):
    return struct.unpack_from("<H", b, at)[0]


def u32(b, at=0):
    return struct.unpack_from("<I", b, at)[0]


def records(raw, start):
    while True:
        kind, size = struct.unpack_from("<HH", raw, start)
        end = start + 4 + size
        check(end <= len(raw), "short BIFF record")
        yield start, end, kind, raw[start + 4 : end]
        if kind == 10:
            break
        start = end


def shared(chunks):
    # CONTINUE starts with a compression flag only inside character data.
    pieces = iter(chunks)
    piece = next(pieces)

    def take(n):
        nonlocal piece
        out = bytearray()
        while len(out) < n:
            if not piece:
                piece = next(pieces)
            k = min(n - len(out), len(piece))
            out.extend(piece[:k])
            piece = piece[k:]
        return out

    for _ in range(u32(take(8), 4)):
        length = u16(take(2))
        flags = take(1)[0]
        runs = u16(take(2)) if flags & 8 else 0
        extra = u32(take(4)) if flags & 4 else 0
        width = 1 + (flags & 1)
        text = bytearray()
        for _ in range(length):
            if not piece:
                width = 1 + (take(1)[0] & 1)
            text.extend(take(width))
            if width == 1:
                text.append(0)
        take(4 * runs + extra)
        yield text.decode("utf-16le")


def number(data, rk):
    if not rk:
        return struct.unpack_from("<d", data)[0]
    bits = struct.unpack_from("<i", data)[0]
    value = bits >> 2 if bits & 2 else struct.unpack("<d", b"\0" * 4 + struct.pack("<i", bits & ~3))[0]
    return value / 100 if bits & 1 else value


def expected(raw):
    globals_ = list(records(raw, 0))
    check(u16(globals_[0][3]) == 0x600, "BIFF8")
    xf = [d.hex() for _, _, k, d in globals_ if k == 0xE0]
    formats = [d.hex() for _, _, k, d in globals_ if k == 0x41E]
    epoch = any(u16(d) for _, _, k, d in globals_ if k == 0x22)
    sst = []
    for i, (_, _, k, data) in enumerate(globals_):
        if k == 0xFC:
            chunks = [data]
            for _, _, kind, part in globals_[i + 1 :]:
                if kind != 0x3C:
                    break
                chunks.append(part)
            sst = list(shared(chunks))
    sheets: dict[str, _Sheet] = {}
    labels = {}
    for _, _, kind, header in globals_:
        if kind != 0x85:
            continue
        part = f"sheet{len(sheets) + 1}"
        offset = u32(header)
        name = header[8:].decode("utf-16le" if header[7] & 1 else "latin1")
        merges: list[list[int]] = []
        sheets[part] = _Sheet(
            name=name,
            offset=offset,
            date1904=epoch,
            merge_spans=merges,
            visibility=["visible", "hidden", "veryHidden"][header[4]],
        )
        cells = list(records(raw, offset))
        for i, (start, end, k, d) in enumerate(cells):
            if k == 0xE5:
                for r, last_r, x, last_x in struct.iter_unpack("<4H", d[2:]):
                    merges.append([r, last_r, x, last_x])
            if k not in (0x201, 0xBE, 0x203, 0x27E, 0xBD, 0xFD, 6):
                continue
            r, x = struct.unpack_from("<HH", d)
            last = u16(d, len(d) - 2) if k in (0xBE, 0xBD) else x
            for col in range(x, last + 1):
                key = part, column(col + 1) + str(r + 1)
                style_pos = 4 + (col - x) * (6 if k == 0xBD else 2)
                style = u16(d, style_pos)
                fmt = u16(bytes.fromhex(xf[style]), 2)
                sst_id = tokens = value = None
                if k in (0x201, 0xBE):
                    t = "blank"
                elif k == 0xFD:
                    sst_id = u32(d, 6)
                    t, value = "str", sst[sst_id]
                else:
                    if k == 6:
                        tokens = d[22 : 22 + u16(d, 20)].hex()
                    if k == 6 and d[12:14] == b"\xff\xff":
                        check(d[6] == 0 and cells[i + 1][2] == 0x207, "unexpected cache kind")
                        t, value = "str", next(shared([struct.pack("<II", 1, 1) + cells[i + 1][3]]))
                    else:
                        t = "d" if 14 <= fmt <= 22 else "n"
                        value = number(d[style_pos + 2 :], k in (0x27E, 0xBD))
                check(key not in labels, "duplicate coordinate")
                labels[key] = (r, col, t, value, sst_id, tokens, [start, end, k, style])
    return sheets, xf, formats, labels


def matches(row, ref, expected_cell, raw, merges):
    r, x, t, value, sst, tokens, span = expected_cell
    cell = row["cells"][ref]
    start, end, _, style = span
    origin = next(
        (
            column(left + 1) + str(top + 1)
            for top, bottom, left, right in merges
            if top <= r <= bottom and left <= x <= right
        ),
        None,
    )
    if not (
        row["row"] == r + 1
        and cell["cell"] == ref
        and cell["type"] == t
        and cell["style"] == style
        and cell["sst_index"] == sst
        and cell["merge_origin"] == origin
        and row["ranges"][ref] == span
        and row["raw"][ref] == raw[start:end].hex()
    ):
        return False
    f = cell["formula"]
    if (f is None) != (tokens is None) or (f and f["attributes"].get("tokens") != tokens):
        return False
    cache = cell["cache"]
    if t == "blank":
        return cache == {"state": "absent"}
    if t == "str":
        if tokens is not None:
            string_end = end + 4 + u16(raw, end + 2)
            evidence = dict(range=[end, string_end], raw=raw[end:string_end].hex())
            if row.get("string_cache", {}).get(ref) != evidence:
                return False
        return cache == (dict(state="present", lexeme=value) if value else dict(state="empty_string"))
    return cache["state"] == "present" and float(cache["lexeme"]) == value


def verify(run, index):
    locations: dict[str, dict[str, dict[str, object]]] = {}
    for line in (run / "locations").read_bytes().splitlines():
        key, loc = json.loads(line)
        by_part = locations.setdefault(key, {})
        check(loc["part"] not in by_part, "duplicate part")
        by_part[loc["part"]] = loc
    books = {}
    for source in documents(index):
        if source["format"] not in ("xls", "doc"):
            continue
        key = source["sha"]
        path = Path("/inputs") / source["file"]
        check(sha(path.read_bytes()) == key, "BIFF input")
        with olefile.OleFileIO(str(path)) as file:
            if not file.exists("Workbook"):
                continue
            raw = file.openstream("Workbook").read()
        sheets, xf, formats, labels = expected(raw)
        loc = locations[key]
        check(sheets.keys() == loc.keys(), "BIFF sheet coverage")
        legacy = loc["sheet1"]["projection"] == "BIFF/calamine"
        if not legacy:
            check(loc["sheet1"]["xf"] == xf and loc["sheet1"]["formats"] == formats, "XF/FORMAT")
        for part, sheet in sheets.items():
            if not legacy:
                check(loc[part]["stream"] == "Workbook" and loc[part]["projection"] == "BIFF/2", "BIFF stream identity")
            for field, value in sheet.items():
                if not legacy or field in ("name", "offset", "visibility"):
                    check(loc[part][field] == value, f"BIFF sheet {part} {field}")
        counts = Counter(
            fields=len(labels),
            correct=0,
            wrong=0,
            missing=0,
            sheets=len(sheets),
            merges=sum(len(s["merge_spans"]) for s in sheets.values()),
            formulas=sum(v[5] is not None for v in labels.values()),
        )
        counts.update(v[2] for v in labels.values())
        digest = sha(encode([key, sheets, xf, formats, list(labels.items())]))
        books[key] = (raw, sheets, labels, counts, digest)
    check(len(books) == 8, "BIFF inventory")
    other = hashlib.sha256()
    with (run / "observations").open("rb") as stream:
        for line in stream:
            key, part, packet = json.loads(line)
            if key not in books:
                other.update(line)
                continue
            raw, sheets, labels, counts, _ = books[key]
            for row in packet.get("records", [packet]):
                for ref in row["cells"]:
                    label = labels.pop((part, ref))
                    ok = matches(row, ref, label, raw, sheets[part]["merge_spans"])
                    counts["correct" if ok else "wrong"] += 1
                    if ok and label[2] != "blank":
                        counts["nonblank_correct"] += 1
    result = {}
    for key, (_, _, labels, counts, digest) in books.items():
        counts["missing"] = len(labels)
        result[key] = dict(labels_sha256=digest, counts=counts)
    print("BIFF", sum((b["counts"] for b in result.values()), Counter()))
    other_locations = {k: v for k, v in locations.items() if k not in books}
    return dict(
        books=result,
        other_blocks_sha256=other.hexdigest(),
        other_locations_sha256=sha(encode(other_locations)),
        olefile=olefile.__version__,
    )
