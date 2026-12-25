"""One region of a synthetic signed-18 raster. Only the crop crosses the boundary."""
from dataclasses import dataclass
from io import BytesIO
import re

from adapters.providers.transports.direct import Direct
from adapters.providers.protocol import Packet
from adapters.wire import require, sha

RULE = "signed-region/1"
MODEL = "tesseract-double"
INSTRUCTION = ("Transcribe only the signed number and optional unit in 001.png for t. "
               "Preserve the decimal comma. Return null if unreadable.")
NUMBER = re.compile(r"-?[0-9]{1,12}(?:,[0-9]{2})?(?: м)?")


def valid(text):
    return type(text) is str and NUMBER.fullmatch(text) is not None


@dataclass(frozen=True)
class Region:
    original: bytes
    evidence: dict
    cause: str
    packet: Packet | None
    local: str | None

    @property
    def key(self):
        return sha([RULE, self.evidence["observations"]["t"]["address"]])

    def record(self):
        return dict(key=self.key, rules=RULE, cause=self.cause, evidence=self.evidence,
                    local=self.local, packet_sha=sha(self.packet.instruction()) if self.packet else None)

    def verify(self):
        row = self.evidence["observations"]["t"]
        fresh = region(self.original, row["address"], row["readings"], self.evidence["method"])
        require(self.packet and self == fresh, "scope")


def region(original, address, readings, method):
    from PIL import Image
    from experiments.learning.synthetic import png, source

    require(type(original) is bytes and len(original) <= 65536
            and sha(original) == address["original"], "original")
    require(type(method.get("best")) is str and re.fullmatch(r"[a-f0-9]{64}", method["best"]),
            "method")
    require(set(readings) in ({"e05", "paddle"}, {"e05", "paddle", "best"})
            and all(s is None or type(s) is str and len(s) <= 256 for s in readings.values()),
            "readings")
    box = address["polygon"]
    require(type(box) is list and len(box) == 4 and all(type(i) is int for i in box),
            "coordinates")
    with Image.open(BytesIO(original), formats=["PNG"]) as im:
        require(im.size == (296, 80) and im.mode == "RGB" and not im.info, "raster")
        x, y, right, bottom = box
        require(0 <= x < right <= im.width and 0 <= y < bottom <= im.height
                and right-x <= 280 and bottom-y <= 64, "coordinates")
        canonical, raw = source(im, box, address["family"], "signed-18")
        require(raw == original and canonical == address, "binding")
        crop = png(im.crop(box))
    require(len(crop) <= 6144, "crop")
    evidence = dict(method=method, target="t", observations={
        "t": dict(address=address, readings=readings, bytes=len(crop), transform=[1, 0, 0, 1, x, y])})
    if valid(readings["e05"]) and readings["e05"] == readings["paddle"]:
        return Region(original, evidence, "agreement", None, readings["e05"])
    if valid(readings.get("best")) and readings["best"] in (readings["e05"], readings["paddle"]):
        return Region(original, evidence, "local_retry", None, readings["best"])
    cause = "ocr_conflict" if all(readings.values()) else "ocr_gap"
    return Region(original, evidence, cause, Packet(("t",), (), INSTRUCTION, crop), None)


def checked_binaries():
    from adapters.ocr.engines.tess_profile import ROOT, TESS, WORK

    lock = (ROOT / "engines/tesseract/control.lock").read_text().splitlines()
    checksums = {WORK / path: digest for digest, path in (line.split() for line in lock)}
    files = [TESS / "bin/tesseract", *(TESS / "lib/x86_64-linux-gnu" / name
             for name in ("libtesseract.so.5", "liblept.so.5"))]
    for path in files:
        require(sha(path.read_bytes()) == checksums[path], "binary")
    return files


class Visual(Direct):
    """The isolated double actually reads the pixels through pinned CPU Tesseract."""
    model = MODEL

    @property
    def revision(self):
        from adapters.ocr.engines.tess_profile import select
        return select("best").model("rus").sha

    @staticmethod
    def ready(revision):
        from adapters.ocr.engines.tess_profile import select, verify

        binary, *libraries = checked_binaries()
        rus = select("best").model("rus")
        require(revision == rus.sha, "revision")
        return binary, libraries, verify(rus.path, rus.sha)

    def mounts(self):
        binary, libraries, model = self.ready(self.profile.revision)
        args = ["--ro-bind", binary, "/tesseract",
                "--ro-bind", model, "/lang/rus.traineddata"]
        for path in libraries:
            args.extend(["--ro-bind", path, "/libtess/"+path.name])
        return args
