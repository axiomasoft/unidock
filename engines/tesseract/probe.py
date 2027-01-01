"""Recognize an image-only synthetic PDF through the live OCR socket."""

import hashlib
import io
import json
import os
import socket
import struct
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from adapters.ocr.service.local_table import MAX_RESPONSE_BYTES
from adapters.ocr.service.model_runtime import ocr_method
from adapters.ocr.service.socket_server import LOCK
from adapters.wire import encode, require

EXPECTED = "123456789"


def page() -> bytes:
    image = Image.new("RGB", (850, 300), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=74)
    for y in (30, 150):
        draw.text((75, y), EXPECTED, fill="black", font=font)
    output = io.BytesIO()
    image.save(output, "PDF", resolution=150)
    return output.getvalue()


def probe() -> None:
    data = page()
    base = hashlib.sha256(LOCK.read_bytes()).hexdigest()
    method = bytes.fromhex(ocr_method(base, os.environ.get("FS_OCR_MODEL_SHA", "")))
    request = {
        "v": 1,
        "method": method.hex(),
        "bytes": len(data),
        "sha": hashlib.sha256(data).hexdigest(),
        "page": 1,
        "object": [1, 0],
        "images": [],
        "rotate": 0,
    }
    msg = encode(request)
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(40)
        sock.connect(str(Path(os.environ.get("FS_OCR_SOCKET", "/ocr-ipc/ocr.sock"))))
        with sock.makefile("rb") as stream:
            require(stream.read(32) == method, "method")
            sock.sendall(struct.pack(">I", len(msg)) + msg + data)
            (size,) = struct.unpack(">I", stream.read(4))
            require(0 < size <= MAX_RESPONSE_BYTES, "size")
            response = json.loads(stream.read(size))
    require(response["request"] == request, "request")
    records = response["records"]
    require(records[0]["kind"] == "region" and records[0]["status"] == "OK", "region")
    words = [row["text"] for row in records if row["kind"] == "word" and row["profile"] == "prepared"]
    require(words == [EXPECTED, EXPECTED], "recognition")


if __name__ == "__main__":
    probe()
