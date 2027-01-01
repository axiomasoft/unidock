"""Offline PDF profile comparison on generated fixtures, independent of production defaults."""

import io
import json
import time
from collections.abc import Iterator
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from adapters.ocr.engines import worker
from adapters.ocr.service.page_prep import STATUS_NATIVE_ONLY, read
from ops.scratch import Scratch


def digital(content: bytes) -> bytes:
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 540 260] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
    ]
    doc = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objects, 1):
        offsets.append(len(doc))
        doc.extend(b"%d 0 obj\n" % i + body + b"\nendobj\n")
    start = len(doc)
    doc.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for pos in offsets:
        doc.extend(b"%010d 00000 n \n" % pos)
    doc.extend(b"trailer << /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % start)
    return bytes(doc)


def scan(label: str) -> bytes:
    image = Image.new("RGB", (850, 300), "white")
    ImageDraw.Draw(image).text((70, 100), label, fill="black", font=ImageFont.load_default(size=68))
    output = io.BytesIO()
    image.save(output, "PDF", resolution=150)
    return output.getvalue()


def cases(labels: tuple[str, ...]) -> Iterator[tuple[str, str, bytes]]:
    for label in labels:
        raw = label.encode()
        line = b"BT /F1 34 Tf 50 130 Td (" + raw + b") Tj ET"
        yield "digital", label, digital(line)
        yield "scan", label, scan(label)
        yield "hidden", label, digital(line + b" BT /F1 34 Tf 3 Tr 50 60 Td (999) Tj ET")
        yield "order", label + " 998", digital(b"BT /F1 34 Tf 50 60 Td (998) Tj ET " + line)
    yield "blank", "", digital(b"q Q")


def compare(path: Path, labels: tuple[str, ...]) -> dict[str, dict[str, int]]:
    results: dict[str, dict[str, int]] = {}
    for kind, expected, body in cases(labels):
        path.write_bytes(body)
        start = time.monotonic_ns()
        meta, image = worker.render_page(path, 1, 200)
        extracted = " ".join(meta["native"]["visible"].split())
        rows = worker.tesseract(image.convert("RGB"), 200, lang="eng")
        observed = " ".join(w["text"] for w in rows)
        profile = read(path, 1, "prepared")
        chosen = (
            profile["native"]["visible"]
            if profile["status"] == STATUS_NATIVE_ONLY
            else " ".join(w["text"] for w in profile["words"])
        )
        elapsed_ms = (time.monotonic_ns() - start) // 1_000_000
        result = results.setdefault(kind, {"count": 0, "native_exact": 0, "ocr_exact": 0, "max_ms": 0})
        result["count"] += 1
        result.setdefault("native_expected", 0)
        result.setdefault("profile_exact", 0)
        result["profile_exact"] += int(" ".join(chosen.split()) == expected)
        result["native_expected"] += int(extracted == ("" if kind == "scan" else expected))
        if kind == "hidden" and meta["native"]["hidden"].strip() != "999":
            raise ValueError("hidden separation")
        result["native_exact"] += int(extracted == expected)
        result["ocr_exact"] += int(observed == expected)
        result["max_ms"] = max(result["max_ms"], elapsed_ms)
    return results


def check_invalid(path: Path) -> None:
    path.write_bytes(b"%PDF-1.4\n%%EOF\n")
    try:
        worker.render_page(path, 1, 200)
    except RuntimeError as err:
        if str(err).strip() == "pdf_render_worker:1:Error: pdf_load:Invalid":
            return
        raise
    raise ValueError("missing catalog accepted")


def main() -> None:
    with Scratch() as root:
        path = Path(root) / "case.pdf"
        check_invalid(path)
        reports = {
            "development": compare(path, ("7214.25", "000523", "214 306", "123456789")),
            "regression": compare(path, ("3456.70", "000187", "834 512", "907362451")),
            "scale_regression": compare(path, ("6082.14", "000946", "162 805", "346052891")),
            "holdout": compare(path, ("4618.27", "000364", "292 183", "621809432")),
        }
    print(json.dumps(reports, sort_keys=True))
    for report in reports.values():
        for result in report.values():
            if result["native_expected"] != result["count"]:
                raise ValueError("native text regression")
            if result["profile_exact"] != result["count"]:
                raise ValueError("profile text regression")


if __name__ == "__main__":
    main()
