"""Deterministic JSON for local adapter messages and experiment records."""

import hashlib
import json


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def encode(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def sha(value):
    return hashlib.sha256(
        value if isinstance(value, bytes) else encode(value)
    ).hexdigest()


def strict(raw):
    def pairs(items):
        require(len(dict(items)) == len(items), "duplicate key")
        return dict(items)

    require(len(raw) <= 1 << 20, "output limit")
    return json.loads(
        raw, object_pairs_hook=pairs, parse_constant=lambda _: require(False, "number")
    )
