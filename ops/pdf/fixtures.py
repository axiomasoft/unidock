"""E05 synthetic inputs only. Never write into the authenticated corpus."""

import re
import struct

from worker import WORK


def stream(meta, body):
    return (
        b"<< "
        + meta
        + b" /Length "
        + str(len(body)).encode()
        + b" >>\nstream\n"
        + body
        + b"\nendstream"
    )


def objects(path):
    return re.findall(rb"(?m)^\d+ 0 obj\n(.*?)\nendobj", path.read_bytes(), re.DOTALL)


def write(name, items, compressed=False):
    data = bytearray(b"%PDF-2.0\n")
    offsets = [0]
    for n, item in enumerate(items, 1):
        offsets.append(len(data))
        if compressed and n == 25:
            continue
        data += f"{n} 0 obj\n".encode() + item + b"\nendobj\n"
    end = len(data)
    if compressed:
        # Filespec 25 resides in ObjStm, its stream body remains a regular object.
        obj = len(offsets)
        data += (
            f"{obj} 0 obj\n".encode()
            + stream(b"/Type /ObjStm /N 1 /First 5", b"25 0 " + items[24])
            + b"\nendobj\n"
        )
        offsets.extend([end, len(data)])
        end = len(data)
        rows = b"".join(
            struct.pack(
                ">BIH",
                *((0, 0, 65535) if i == 0 else (2, obj, 0) if i == 25 else (1, v, 0)),
            )
            for i, v in enumerate(offsets)
        )
        data += (
            f"{obj + 1} 0 obj\n".encode()
            + stream(
                f"/Type /XRef /W [1 4 2] /Size {len(offsets)} /Root 1 0 R".encode(),
                rows,
            )
            + b"\nendobj\n"
        )
    else:
        data += f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode()
        data += b"".join(b"%010d 00000 n \n" % n for n in offsets[1:])
        data += f"trailer << /Size {len(offsets)} /Root 1 0 R >>\n".encode()
    data += f"startxref\n{end}\n%%EOF\n".encode()
    path = WORK / name
    path.write_bytes(data)
    return path


def book(note=492, unit="x1000", image=True):
    items = objects(WORK / "long.pdf")
    assert len(items) == 1004
    items[3] = objects(WORK / "mixed.pdf")[3]
    for i in [316, 317, 318, *range(482, 489), note]:
        items[i * 2 + 2] = items[i * 2 + 2].replace(b"200 200", b"360 240")
        label = {
            316: "Table A Qty * row-1",
            317: "Table A Qty * row-2 stamp",
            318: "Table A Qty * row-3 continued",
            note: f"* units {unit}",
        }.get(i, f"page {i}")
        raster = (
            "q 360 0 0 192 0 24 cm /Grid Do Q "
            if image and (i == 317 or 482 <= i <= 488)
            else ""
        )
        items[i * 2 + 3] = stream(
            b"", f"{raster}BT /F 10 Tf 12 224 Td ({label}) Tj ET".encode()
        )
    return write(f"book-{note}-{unit}-{image}.pdf", items)


def extra():
    items = objects(WORK / "mixed.pdf")
    items[0] = (
        items[0]
        .replace(b"/Names [(a) 21 0 R (b) 23 0 R]", b"/Kids [27 0 R]")
        .replace(b"/AF [25", b"/StructTreeRoot << /K [<< /AF [25 0 R] >>] >> /AF [25")
    )
    items.append(b"<< /Names [(a) 21 0 R (b) 23 0 R] >>")
    items[4] = items[4].replace(b"/Parent", b"/AF [25 0 R] /Annots [28 0 R] /Parent")
    items.append(
        b"<< /Type /Annot /Subtype /FileAttachment /Rect [20 15 38 33] /FS 25 0 R /AF [25 0 R] /Contents (check) >>"
    )
    items[3] = items[3].replace(b"/XObject", b"/XObject /AF [25 0 R]")
    items.append(b"<< /Type /Filespec /F (stale) /EF << /F 26 0 R >> >>")
    write("nested.pdf", items, True)
    items[26] = b"<< /Kids [27 0 R] >>"
    write("cycle.pdf", items)
    items = objects(WORK / "mixed.pdf")
    table = items[17].split(b"stream\n")[1].split(b"\nendstream")[0]
    items[17] = stream(b"", table[table.index(b"20 60 m 330") :])
    write("hybrid.pdf", items)
    items = objects(WORK / "mixed.pdf")
    items[4] = (
        items[4]
        .replace(b"/S 4 0 R", b"/S 4 0 R /F1 27 0 R")
        .replace(b"/MediaBox", b"/CropBox [10 10 350 230] /UserUnit 2 /MediaBox")
    )
    items.append(
        stream(
            b"/Type /XObject /Subtype /Form /BBox [0 0 330 210] /Matrix [1 0 0 1 10 20] /Resources << /XObject << /S 4 0 R >> >>",
            b"q 180 0 0 96 10 20 cm /S Do Q q 90 0 0 48 110 50 cm /S Do Q",
        )
    )
    items[5] = stream(b"", b"q /F1 Do Q 15 15 m 30 55 l 26 45 l 40 49 l S")
    write("form.pdf", items)
    items[4] = items[4].replace(b"/UserUnit 2", b"/UserUnit 1")
    write("form1.pdf", items)
