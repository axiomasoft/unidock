"""Read-only projection of ocr/1 and ocr/2 cell observations. No files, labels or database access."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from adapters.wire import parse_decimal as decimal


@dataclass(frozen=True)
class Reading:
    address: dict
    profile: str
    text: str
    words: tuple
    conflict: bool
    resolution: dict | None = None
    secondary_readings: dict | None = None


@dataclass(frozen=True)
class StreamTable:
    columns: int
    header_row: int
    above_text: str
    rows: tuple[tuple[int, dict[int, Reading], str], ...]


def key(text):
    value = decimal(text)
    return ("number", value) if value is not None else ("text", " ".join(text.split()))


class Table:
    def __init__(self, items):
        self.items: dict[int, dict[str, Any]] = {}
        self.tables: dict[int, dict] = {}
        self.cells_by_table: dict[int, dict] = {}
        self.seals: list[dict] = []
        self.cells = {}
        self.layout = None
        current_tid: int | None = None
        identity = None
        for item in items:
            a, v = item["address"], item["value"]
            stamp = (a["space"], a["rev"], a["snap"], a["part"], v["source_sha"], v["method"], v["page"])
            row = v["row"]
            identity = identity or stamp
            if (
                identity != stamp
                or row != len(self.items) + 1
                or v["v"] not in (1, 2)
                or a["part"] != f"ocr{v['page']}"
                or a["ref"] != f"{a['part']}-row{row}"
                or a["selector"] != dict(kind="record", path=[str(row)])
            ):
                raise ValueError("foreign or incomplete observation")
            obs = v["observation"]
            self.items[row] = item
            if obs["kind"] == "seal":
                self.seals.append(obs)
            elif obs["kind"] == "table":
                tid = obs["table_id"] if "table_id" in obs else len(self.tables)
                if tid in self.tables:
                    raise ValueError("ambiguous layout")
                self.tables[tid] = obs
                self.cells_by_table[tid] = {}
                current_tid = tid
                if self.layout is None:
                    self.layout = obs
                    self.cells = self.cells_by_table[tid]
            elif obs["kind"] == "cell":
                tid = obs.get("table_id", current_tid)
                if tid is None or tid not in self.cells_by_table:
                    raise ValueError("ambiguous cell")
                origin = obs["rows"][0], obs["columns"][0]
                if origin in self.cells_by_table[tid]:
                    raise ValueError("ambiguous cell")
                self.cells_by_table[tid][origin] = item
        self.columns = len(self.layout["x"]) - 1 if self.layout else 0

    def project_table(self, table_id, profile):
        """Yield `(origin, Reading)` for a single table id preserving conflict resolution."""
        table_cells = self.cells_by_table.get(table_id)
        if not table_cells:
            return
        metadata = self.items[1]["value"]["observation"]["profiles"]
        resolved = [p for p in profile if p in metadata and metadata[p]["correction"] is not None]
        allowed = resolved or profile
        for origin, item in table_cells.items():
            obs = item["value"]["observation"]
            variants = obs["readings"]

            def rank(p, variants=variants):
                meta = self.items[1]["value"]["observation"]["profiles"][p]
                ids = variants[p]["words"]
                if not ids:
                    raise ValueError("empty reading")
                scores = [Decimal(str(self.items[i]["value"]["observation"]["confidence"])) for i in ids]
                return meta["correction"] is not None, sum(scores) / len(ids)

            chosen = max((p for p in allowed if p in variants), key=rank, default=None)
            if chosen is None:
                continue
            data = variants[chosen]
            words = tuple(self.items[i] for i in data["words"])
            if not words or any(
                w["value"]["observation"]["kind"] != "word" or w["value"]["observation"]["profile"] != chosen
                for w in words
            ):
                raise ValueError("foreign word")
            text = data["text"]
            source = " ".join(w["value"]["observation"]["text"] for w in words)
            if source.split() != text.split():
                raise ValueError("inconsistent transcription")
            resolution = obs.get("resolution") if isinstance(obs.get("resolution"), dict) else None
            secondary = obs.get("secondary_readings") if isinstance(obs.get("secondary_readings"), dict) else None
            raw_conflict = len({key(v["text"]) for v in variants.values()}) > 1
            conflict = False if (resolution and resolution.get("resolved_conflict")) else raw_conflict
            yield (
                origin,
                Reading(
                    item["address"],
                    chosen,
                    text,
                    words,
                    conflict,
                    resolution=resolution,
                    secondary_readings=secondary,
                ),
            )

    def project(self, profile):
        """One proposal per cell for the primary table. Keep alternatives and conflicts explicit."""
        if not self.tables:
            return
        first_tid = next(iter(self.tables))
        yield from self.project_table(first_tid, profile)

    def project_all(self, profile):
        """Yield `(table_id, origin, Reading)` across all tables in observation order."""
        for tid in self.tables:
            for origin, reading in self.project_table(tid, profile):
                yield tid, origin, reading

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
        hrows: list[list[Any]] = []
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
        if hdr_idx is None or centers is None:
            return None
        k = len(centers)
        bounds = [0.0, *((centers[i] + centers[i + 1]) / 2 for i in range(k - 1)), cw]
        above_text = " ".join(w[4] for _, rws in hrows[:hdr_idx] for w in sorted(rws, key=lambda b: b[2]))
        rows = []
        for ri, (_, rws) in enumerate(hrows[hdr_idx + 1 :], hdr_idx + 1):
            rws.sort(key=lambda b: b[2])
            by_col: dict[int, list[Any]] = {}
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
