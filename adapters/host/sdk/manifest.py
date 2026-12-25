"""Overridable builder producing validated D18 host-ingest/1 manifests."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
from pathlib import Path
from typing import Any

from .errors import SchemaError
from .schemas import _read_input_bytes, _sha256_hex, validate_manifest


class IngestManifestBuilder:
    """Overridable builder producing validated D18 host-ingest/1 manifests."""

    def make_delivery_key(
        self,
        *,
        object_key: str,
        version_key: str,
        occurrence: str,
        sha: str,
        version_no: int,
    ) -> str:
        digest = hashlib.sha256(
            f"{object_key}:{version_key}:{occurrence}:{version_no}:{sha}".encode("utf-8")
        ).hexdigest()[:24]
        return f"dlv_{digest}"

    def make_acl(
        self,
        *,
        object_key: str,
        occurrence: str,
        origin: Sequence[Mapping[str, Any]],
        acl: str | None,
    ) -> str:
        return acl if acl is not None else "acl"

    def build_direct(
        self,
        path_or_bytes: bytes | bytearray | Path | str,
        *,
        object_key: str,
        version_key: str = "1",
        version_no: int = 1,
        delivery_key: str | None = None,
        acl: str | None = None,
        kind: str = "document",
    ) -> tuple[dict[str, Any], bytes]:
        data = _read_input_bytes(path_or_bytes)
        sha = _sha256_hex(data)
        resolved_acl = self.make_acl(object_key=object_key, occurrence="direct", origin=(), acl=acl)
        key = delivery_key or self.make_delivery_key(
            object_key=object_key,
            version_key=version_key,
            occurrence="direct",
            sha=sha,
            version_no=version_no,
        )
        manifest = validate_manifest(
            {
                "v": 1,
                "delivery_key": key,
                "external": {
                    "kind": kind,
                    "object_key": object_key,
                    "version_key": version_key,
                    "occurrence": "direct",
                },
                "version_no": version_no,
                "origin": [],
                "acl": resolved_acl,
                "bytes": len(data),
                "sha": sha,
            }
        )
        return manifest, data

    def build_archive_entry(
        self,
        path_or_bytes: bytes | bytearray | Path | str,
        *,
        object_key: str,
        version_key: str,
        occurrence: str,
        origin: Sequence[Mapping[str, Any]],
        version_no: int = 1,
        delivery_key: str | None = None,
        acl: str | None = None,
        kind: str = "document",
    ) -> tuple[dict[str, Any], bytes]:
        if occurrence == "direct":
            raise SchemaError("archive entry occurrence cannot be 'direct'", code="BadSchema")
        if not origin:
            raise SchemaError("archive entry requires non-empty origin chain", code="BadSchema")
        data = _read_input_bytes(path_or_bytes)
        sha = _sha256_hex(data)
        origin_list = [dict(step) for step in origin]
        resolved_acl = self.make_acl(
            object_key=object_key,
            occurrence=occurrence,
            origin=origin_list,
            acl=acl,
        )
        key = delivery_key or self.make_delivery_key(
            object_key=object_key,
            version_key=version_key,
            occurrence=occurrence,
            sha=sha,
            version_no=version_no,
        )
        manifest = validate_manifest(
            {
                "v": 1,
                "delivery_key": key,
                "external": {
                    "kind": kind,
                    "object_key": object_key,
                    "version_key": version_key,
                    "occurrence": occurrence,
                },
                "version_no": version_no,
                "origin": origin_list,
                "acl": resolved_acl,
                "bytes": len(data),
                "sha": sha,
            }
        )
        return manifest, data
