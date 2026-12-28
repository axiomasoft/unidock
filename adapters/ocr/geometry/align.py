"""Conservative page alignment across native and OCR text layers.

Compare one page in reading order. An accepted alignment retains the source layer
and one-based line number. It says nothing about the truth of OCR-only additions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Line:
    text: str
    native: int | None
    ocr: int


def key(text: str) -> str:
    return re.sub(
        r"[\t \u00a0\u1680\u180e\u2000-\u200a\u202f\u205f\u3000]+",
        " ",
        text.strip(" \t\r\v"),
    )


def align(native: str, ocr: str) -> list[Line] | None:
    if any(text.count("\n") > 100_000 or "\0" in text for text in (native, ocr)):
        return None
    originals = [(k, i, line) for i, line in enumerate(native.split("\n"), 1) if (k := key(line))]
    known = {k for k, _, _ in originals}
    matched = extra = 0
    result: list[Line] = []
    for number, line in enumerate(ocr.split("\n"), 1):
        k = key(line)
        if matched < len(originals) and k == originals[matched][0]:
            _, i, exact = originals[matched]
            result.append(Line(exact, i, number))
            matched += 1
        elif k in known:
            return None
        else:
            result.append(Line(line, None, number))
            extra += sum(not ch.isspace() for ch in k)
    return result if matched == len(originals) and extra >= 3 else None


__all__ = ["Line", "align", "key"]
