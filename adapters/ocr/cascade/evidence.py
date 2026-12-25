"""EvidenceBundle: bounded 300-400 DPI PNG crop + context + stable address for escalation."""
from dataclasses import dataclass
import hashlib
import io
import json
from typing import Any

from PIL import Image

from adapters.providers.protocol import Packet

MIN_EVIDENCE_DPI = 300
MAX_EVIDENCE_DPI = 400
MAX_EVIDENCE_PNG_BYTES = 2 << 20


def crop_evidence_png(
    page_image: Image.Image,
    box: tuple[int, int, int, int],
    *,
    dpi: int = 300,
    pad: int = 16,
) -> tuple[bytes, tuple[int, int], str]:
    """Crop `box` with padding at 300-400 DPI and encode as a bounded PNG."""
    if not (MIN_EVIDENCE_DPI <= dpi <= MAX_EVIDENCE_DPI):
        raise ValueError(f"evidence dpi must be in [{MIN_EVIDENCE_DPI}, {MAX_EVIDENCE_DPI}]")
    x0, y0, x1, y1 = (int(v) for v in box)
    if x1 <= x0 or y1 <= y0:
        raise ValueError("invalid crop box")
    left = max(0, x0 - pad)
    top = max(0, y0 - pad)
    right = min(page_image.width, x1 + pad)
    bottom = min(page_image.height, y1 + pad)
    if right <= left or bottom <= top:
        raise ValueError("crop outside page bounds")
    crop = page_image.crop((left, top, right, bottom))
    buf = io.BytesIO()
    crop.save(buf, format="PNG", dpi=(dpi, dpi))
    png = buf.getvalue()
    if len(png) > MAX_EVIDENCE_PNG_BYTES:
        raise ValueError("evidence png exceeds limit")
    return png, (crop.width, crop.height), hashlib.sha256(png).hexdigest()


@dataclass(frozen=True)
class EvidenceBundle:
    bundle_id: str
    address: dict[str, Any]
    pdf_mpt: tuple[tuple[int, int], ...] | None
    dpi: int
    png_bytes: bytes
    png_sha: str
    image_size: tuple[int, int]
    header: str
    footnotes: tuple[str, ...]
    candidates: tuple[str, ...]
    conflict_card: dict[str, Any] | None = None
    neighbors: dict[str, str] | None = None

    @classmethod
    def create(
        cls,
        *,
        address: dict[str, Any],
        png_bytes: bytes,
        image_size: tuple[int, int],
        dpi: int = 300,
        pdf_mpt=None,
        header: str = "",
        footnotes: tuple[str, ...] = (),
        candidates: tuple[str, ...] = (),
        conflict_card: dict[str, Any] | None = None,
        neighbors: dict[str, str] | None = None,
    ) -> "EvidenceBundle":
        if not (MIN_EVIDENCE_DPI <= dpi <= MAX_EVIDENCE_DPI):
            raise ValueError(f"evidence dpi must be in [{MIN_EVIDENCE_DPI}, {MAX_EVIDENCE_DPI}]")
        if len(png_bytes) > MAX_EVIDENCE_PNG_BYTES:
            raise ValueError("evidence png exceeds limit")
        png_sha = hashlib.sha256(png_bytes).hexdigest()
        mpt = tuple((int(p[0]), int(p[1])) for p in pdf_mpt) if pdf_mpt else None
        key = json.dumps(
            dict(address=address, png_sha=png_sha, dpi=dpi, candidates=list(candidates)),
            sort_keys=True,
            ensure_ascii=False,
        ).encode("utf-8")
        return cls(
            bundle_id=hashlib.sha256(key).hexdigest()[:20],
            address=address,
            pdf_mpt=mpt,
            dpi=dpi,
            png_bytes=png_bytes,
            png_sha=png_sha,
            image_size=(int(image_size[0]), int(image_size[1])),
            header=header,
            footnotes=tuple(footnotes),
            candidates=tuple(candidates),
            conflict_card=conflict_card,
            neighbors=dict(neighbors) if neighbors else None,
        )

    def to_metadata_dict(self) -> dict[str, Any]:
        return dict(
            bundle_id=self.bundle_id,
            address=self.address,
            pdf_mpt=[list(p) for p in self.pdf_mpt] if self.pdf_mpt else None,
            dpi=self.dpi,
            png_sha=self.png_sha,
            png_bytes=len(self.png_bytes),
            image_size=list(self.image_size),
            header=self.header,
            footnotes=list(self.footnotes),
            candidates=list(self.candidates),
            conflict_card=self.conflict_card,
            neighbors=self.neighbors,
        )

    def to_provider_packet(self, targets: str | tuple[str, ...] = "value") -> Packet:
        names = (targets,) if isinstance(targets, str) else tuple(targets)
        context_keys = []
        payload: dict[str, Any] = {
            "bundle_id": self.bundle_id,
            "address": self.address,
            "ocr_candidates": list(self.candidates),
        }
        if self.header:
            context_keys.append("header")
            payload["header"] = self.header
        if self.footnotes:
            context_keys.append("footnotes")
            payload["footnotes"] = list(self.footnotes)
        if self.neighbors:
            context_keys.append("neighbors")
            payload["neighbors"] = self.neighbors
        if self.conflict_card:
            context_keys.append("conflict_card")
            payload["conflict_card"] = self.conflict_card
        return Packet(
            targets=names,
            context=tuple(context_keys),
            text=json.dumps(payload, sort_keys=True, ensure_ascii=False),
            png=self.png_bytes,
        )
