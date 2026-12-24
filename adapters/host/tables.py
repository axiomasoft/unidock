"""Read-only projection of ocr/1 cell observations. No files, labels or database access."""

from dataclasses import dataclass
from decimal import Decimal
import re


@dataclass(frozen=True)
class Reading:
    address: dict
    profile: str
    text: str
    words: tuple
    conflict: bool


@dataclass(frozen=True)
class StreamTable:
    columns: int
    header_row: int
    above_text: str
    rows: tuple[tuple[int, dict[int, Reading], str], ...]


def decimal(text):
    """Treat 1.234 and 1,234 as ambiguous without an explicit locale."""
    text = " ".join(text.strip().split()).replace("−", "-")
    if len(text) > 80 or not re.fullmatch(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?: [0-9]{3})+)(?:[.,][0-9]+)?", text):
        return None
    if re.fullmatch(r"[+-]?[0-9]{1,3}[.,][0-9]{3}", text):
        return None
    return Decimal(text.replace(" ", "").replace(",", "."))


def key(text):
    value = decimal(text)
    return ("number", value) if value is not None else ("text", " ".join(text.split()))


class Table:
    def __init__(self, items):
        self.items = {}
        self.cells = {}
        self.layout = None
        identity = None
        for item in items:
            a, v = item["address"], item["value"]
            stamp = (a["space"], a["rev"], a["snap"], a["part"], v["source_sha"], v["method"], v["page"])
            row = v["row"]
            identity = identity or stamp
            if (
                identity != stamp
                or row != len(self.items) + 1
                or v["v"] != 1
                or a["part"] != f"ocr{v['page']}"
                or a["ref"] != f"{a['part']}-row{row}"
                or a["selector"] != dict(kind="record", path=[str(row)])
            ):
                raise ValueError("foreign or incomplete observation")
            obs = v["observation"]
            self.items[row] = item
            if obs["kind"] == "table":
                if self.layout:
                    raise ValueError("ambiguous layout")
                self.layout = obs
            if obs["kind"] == "cell":
                origin = obs["rows"][0], obs["columns"][0]
                if origin in self.cells or not self.layout:
                    raise ValueError("ambiguous cell")
                self.cells[origin] = item
        self.columns = len(self.layout["x"]) - 1 if self.layout else 0

    def project(self, profile):
        """One proposal per cell. Preserve the alternatives and keep conflicts explicit."""
        metadata = self.items[1]["value"]["observation"]["profiles"]
        resolved = [p for p in profile if p in metadata and metadata[p]["correction"] is not None]
        # An unresolved rotation must not fill a blank left by a resolved profile.
        allowed = resolved or profile
        for origin, item in self.cells.items():
            variants = item["value"]["observation"]["readings"]

            def rank(p, variants=variants):
                # Prefer a resolved orientation, then the mean confidence of that reading.
                meta = self.items[1]["value"]["observation"]["profiles"][p]
                ids = variants[p]["words"]
                if not ids:
                    raise ValueError("empty reading")
                scores = [Decimal(self.items[i]["value"]["observation"]["confidence"]) for i in ids]
                return meta["correction"] is not None, sum(scores) / len(ids)

            chosen = max((p for p in allowed if p in variants), key=rank, default=None)
            if chosen is None:
                continue
            data = variants[chosen]
            words = tuple(self.items[i] for i in data["words"])
            if not words or any(
                w["value"]["observation"]["kind"] != "word"
                or w["value"]["observation"]["profile"] != chosen
                for w in words
            ):
                raise ValueError("foreign word")
            text = data["text"]
            source = " ".join(w["value"]["observation"]["text"] for w in words)
            if source.split() != text.split():
                raise ValueError("inconsistent transcription")
            yield (
                origin,
                Reading(
                    item["address"],
                    chosen,
                    text,
                    words,
                    len({key(v["text"]) for v in variants.values()}) > 1,
                ),
            )

    def stream_rows(self, profiles, *, min_columns=6, row_tol=5.5):
        """Reconstruct a borderless table from D18 word geometry anchored on a numbered 1..K header."""
        region = self.items[1]["value"]["observation"]
        crop = region.get("crop")
        if not crop or len(crop) != 4:
            return None
        cw, ch = float(crop[2]), float(crop[3])
        meta = region["profiles"]
        chosen = next(
            (p for p in profiles if p in meta and meta[p].get("correction") is not None),
            None,
        )
        if chosen is None:
            return None
        boxes = []
        for item in self.items.values():
            obs = item["value"]["observation"]
            if obs["kind"] != "word" or obs.get("profile") != chosen or not obs.get("text", "").strip():
                continue
            pts = obs["pdf_mpt"]
            xs = [p[0] / 1000 for p in pts]
            vs = [ch - p[1] / 1000 for p in pts]
            boxes.append((min(vs), max(vs), min(xs), max(xs), obs["text"], item))
        if not boxes:
            return None
        boxes.sort(key=lambda b: (b[0] + b[1]) / 2)
        hrows = []
        for b in boxes:
            yc = (b[0] + b[1]) / 2
            if hrows and abs(yc - hrows[-1][0]) < row_tol:
                hrows[-1][1].append(b)
                hrows[-1][0] = sum((w[0] + w[1]) / 2 for w in hrows[-1][1]) / len(hrows[-1][1])
            else:
                hrows.append([yc, [b]])
        hdr_idx, centers = None, None
        for ri, (_, rws) in enumerate(hrows):
            rws.sort(key=lambda b: b[2])
            toks = [w[4].strip() for w in rws]
            if len(toks) >= min_columns and toks == [str(k) for k in range(1, len(toks) + 1)]:
                cs = [(w[2] + w[3]) / 2 for w in rws]
                if all(cs[i] < cs[i + 1] for i in range(len(cs) - 1)):
                    hdr_idx, centers = ri, cs
                    break
        if hdr_idx is None:
            return None
        k = len(centers)
        if k == 8:
            # Standard SSR layout: narrow col 0/1, wide col 2, five numeric cost cols 3..7.
            bounds = [
                0.0,
                (centers[0] + centers[1]) / 2 - 10.0,
                (centers[1] + centers[2]) / 2 - 15.0,
                (centers[2] + centers[3]) / 2 + 18.0,
                (centers[3] + centers[4]) / 2,
                (centers[4] + centers[5]) / 2,
                (centers[5] + centers[6]) / 2,
                (centers[6] + centers[7]) / 2,
                cw,
            ]
        else:
            bounds = [0.0, *((centers[i] + centers[i + 1]) / 2 for i in range(k - 1)), cw]
        above_text = " ".join(w[4] for _, rws in hrows[:hdr_idx] for w in sorted(rws, key=lambda b: b[2]))
        rows = []
        for ri, (_, rws) in enumerate(hrows[hdr_idx + 1:], hdr_idx + 1):
            rws.sort(key=lambda b: b[2])
            by_col = {}
            for b in rws:
                xc = (b[2] + b[3]) / 2
                col = next((c for c in range(k) if bounds[c] <= xc < bounds[c + 1]), k - 1)
                by_col.setdefault(col, []).append(b)
            cells = {}
            for col, ws in by_col.items():
                txt = " ".join(w[4] for w in ws)
                w_items = tuple(w[5] for w in ws)
                cells[col] = Reading(w_items[0]["address"], chosen, txt, w_items, False)
            full = " ".join(w[4] for w in rws)
            rows.append((ri, cells, full))
        return StreamTable(k, hdr_idx, above_text, tuple(rows))
