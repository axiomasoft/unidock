"""Dry-run of the trusted Review::pixel_example boundary. Never exports a training pair."""

import re
from datetime import datetime

from adapters.wire import require, sha

from .synthetic import PROCESSORS


def preview(read_live, source, processor, issues, now):
    """Call the lab coordinator, not a stored reply. A failed live check invalidates the batch.

    Returned digests are for comparing two passes only. The PG value lacks
    family/split proofs required for the synthetic-only authority in this trial.
    """
    require(
        processor in PROCESSORS and source and issues and len(issues) <= 256, "scope"
    )
    rows = {}
    labels = {}
    for issue in sorted(set(issues)):
        value = read_live(source, issue, "general", processor)
        require(
            value
            and value["v"] == 1
            and value["source"] == source
            and value["issue"] == issue
            and value["kind"] == "ocr"
            and value["purpose"] == "general"
            and value["processor"] == processor,
            "scope",
        )
        grant = value["grant"]
        expires = datetime.fromisoformat(grant["expires"])
        require(
            grant["id"] and expires.tzinfo and expires.timestamp() > now(), "expired"
        )
        require(
            value["reviewer"]
            and value["author"]
            and value["reviewer"] != value["author"],
            "review",
        )
        proposal = value["proposal"]
        require(
            isinstance(proposal, str)
            and proposal.strip()
            and len(proposal.splitlines()) == 1
            and proposal.isprintable()
            and len(proposal) <= 1024,
            "line",
        )
        observation = value["observation"]
        target = observation["inputs"][value["item"]]
        address = target["address"]
        pixels = value["pixels"]
        for digest in (
            value["method"],
            value["review_sha"],
            target["original_sha"],
            address["selector"]["transform"],
            pixels["tile_sha"],
            pixels["pixels_sha"],
        ):
            require(re.fullmatch("[0-9a-f]{64}", digest), "digest")
        require(
            address["v"] == 1
            and all(address[k] for k in ("space", "rev", "snap", "part", "ref")),
            "address",
        )
        require(
            pixels["state"] == "pixels"
            and target["value"] == {k: v for k, v in pixels.items() if k != "rgb"},
            "observation",
        )
        x, y, right, bottom = pixels["crop"]
        require(0 <= x < right <= x + 256 and 0 <= y < bottom <= y + 256, "extent")
        require(
            len(pixels["rgb"]) == 6 * (right - x) * (bottom - y)
            and sha(bytes.fromhex(pixels["rgb"])) == pixels["pixels_sha"],
            "crop",
        )
        key = (right - x, bottom - y, pixels["pixels_sha"])
        require(labels.setdefault(key, proposal) == proposal, "conflict")
        # Include the whole observation (all context inputs), current grant and evidence in the identity.
        rows[issue] = sha(value)
    return {
        "issues": len(rows),
        "unique": len(labels),
        "digest": sha(rows),
        "exported": 0,
    }
