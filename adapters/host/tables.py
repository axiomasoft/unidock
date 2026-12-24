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
