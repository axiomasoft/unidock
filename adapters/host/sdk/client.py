"""High-level host-side D18 client with snapshot pinning and address binding checks."""

from __future__ import annotations

from collections.abc import Mapping
import json
import time
from typing import Any

from adapters.wire import encode
from .consumers import ResultConsumer
from .docker import HostTransport
from .errors import (
    AuthorityUnavailableError,
    HostClientError,
    ReceiptConflictError,
    SchemaError,
    raise_for_wire_error,
)
from .manifest import IngestManifestBuilder
from .policy import PolicyHook
from .schemas import (
    _READ_VALIDATOR,
    _RESPONSE_VALIDATOR,
    _sha256_hex,
    validate_address,
    validate_feedback,
    validate_manifest,
)


class HostClient:
    """High-level host-side D18 client wrapping transport, manifest builder, and policy hook."""

    def __init__(
        self,
        transport: HostTransport,
        *,
        policy: PolicyHook | None = None,
        builder: IngestManifestBuilder | None = None,
    ) -> None:
        self.transport = transport
        self.policy = policy if policy is not None else PolicyHook()
        self.builder = builder if builder is not None else IngestManifestBuilder()

    def _validate_ingest_reply(self, reply: Mapping[str, Any]) -> dict[str, Any]:
        obj = json.loads(encode(dict(reply)))
        errors = list(_RESPONSE_VALIDATOR.iter_errors(obj))
        if errors:
            raise SchemaError(errors[0].message, code="BadSchema")
        if obj["status"] == "error":
            raise_for_wire_error(obj["error"], retry=obj["retry"])
        return obj["data"]

    def _validate_read_reply(self, reply: Mapping[str, Any]) -> dict[str, Any]:
        obj = json.loads(encode(dict(reply)))
        errors = list(_READ_VALIDATOR.iter_errors(obj))
        if errors:
            raise SchemaError(errors[0].message, code="BadSchema")
        if obj["status"] == "error":
            raise_for_wire_error(obj["error"], retry=obj["retry"])
        return obj["data"]

    def ingest(self, manifest: Mapping[str, Any], data: bytes) -> dict[str, Any]:
        checked = validate_manifest(manifest)
        if len(data) != checked["bytes"] or _sha256_hex(data) != checked["sha"]:
            raise ReceiptConflictError("manifest_bytes_or_sha_mismatch", code="Conflict")
        self.policy.before_ingest(checked)
        reply = self.transport.ingest(checked, data)
        result = self._validate_ingest_reply(reply)
        if result.get("state") != "accepted":
            raise SchemaError("expected_accepted_receipt", code="BadSchema")
        return result

    def status(self, manifest: Mapping[str, Any]) -> dict[str, Any]:
        checked = validate_manifest(manifest)
        reply = self.transport.status(checked)
        return self._validate_ingest_reply(reply)

    def recover_receipt(self, manifest: Mapping[str, Any]) -> dict[str, Any] | None:
        """Recover a durable receipt after a lost ingest response via host.status."""
        result = self.status(manifest)
        if result.get("state") == "accepted":
            return result
        if result.get("state") == "absent":
            return None
        raise SchemaError(f"unexpected_status_state:{result.get('state')}", code="BadSchema")

    def read_page(
        self,
        receipt: Mapping[str, Any],
        *,
        after: Mapping[str, Any] | None = None,
        limit: int = 128,
    ) -> dict[str, Any]:
        if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 128):
            raise SchemaError("page_limit_out_of_range", code="BadSchema")
        query: dict[str, Any] = {"page": {"limit": limit, "after": dict(after) if after else None}}
        self.policy.before_read(receipt, query)
        reply = self.transport.read(dict(receipt), query)
        return self._validate_read_reply(reply)

    def read_address(self, receipt: Mapping[str, Any], address: Mapping[str, Any]) -> dict[str, Any]:
        addr = validate_address(address)
        query = {"address": addr}
        self.policy.before_read(receipt, query)
        reply = self.transport.read(dict(receipt), query)
        result = self._validate_read_reply(reply)
        if result["state"] == "item" and encode(result["item"]["address"]) != encode(addr):
            raise ReceiptConflictError("address_mismatch", code="Conflict")
        return result

    def read_all(
        self,
        receipt: Mapping[str, Any],
        consumer: ResultConsumer,
        *,
        limit: int = 128,
        poll_attempts: int = 24,
        poll_interval_s: float = 0.1,
        max_pages: int = 10_000,
    ) -> dict[str, Any]:
        after = consumer.load_cursor(receipt)
        pages = 0
        items_count = 0
        gaps_count = 0
        seen_gap_parts: set[str] = set()
        first_meta: dict[str, Any] | None = None
        last_meta: dict[str, Any] = {}

        while pages < max_pages:
            page_data = None
            for _ in range(max(1, poll_attempts)):
                res = self.read_page(receipt, after=after, limit=limit)
                state = res["state"]
                if state == "page":
                    page_data = res
                    break
                if state == "pending":
                    time.sleep(poll_interval_s)
                    continue
                if state == "failed":
                    raise HostClientError(res["reason"], code=res["reason"])
                raise SchemaError(f"unexpected_read_state:{state}", code="BadSchema")
            if page_data is None:
                raise AuthorityUnavailableError("snapshot_pending_timeout", code="Unavailable")

            meta = {k: page_data[k] for k in ("space", "rev", "snap", "reader")}
            if first_meta is None:
                first_meta = meta
            if meta != first_meta or meta["rev"] != receipt["rev"]:
                raise ReceiptConflictError("snapshot_changed_mid_read", code="Conflict")

            pages += 1
            part = page_data["part"]
            consumer.on_part(receipt, part)
            if part["state"] == "gap" and str(part["id"]) not in seen_gap_parts:
                seen_gap_parts.add(str(part["id"]))
                gaps_count += 1
                consumer.on_gap(receipt, part, part["reason"] or "gap")

            for item in page_data["items"]:
                a = item["address"]
                if a["part"] != part["id"] or any(a[k] != page_data[k] for k in ("space", "rev", "snap")):
                    raise ReceiptConflictError("item_address_unbound", code="Conflict")
                self.policy.before_consume(receipt, part, item)
                consumer.on_item(receipt, part, item)
                items_count += 1

            after = page_data["next"]
            consumer.save_cursor(receipt, after)
            last_meta = {
                **meta,
                "inventory": page_data["inventory"],
                "expected": page_data["expected"],
                "reason": page_data["reason"],
            }
            if after is None:
                summary = {
                    **last_meta,
                    "pages": pages,
                    "items": items_count,
                    "gaps": gaps_count,
                }
                consumer.on_complete(receipt, summary)
                return summary
        raise HostClientError("pagination_limit_exceeded", code="Limit")

    def register_feedback(
        self,
        receipt: Mapping[str, Any],
        feedback_payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        checked = validate_feedback(feedback_payload)
        self.policy.before_feedback(receipt, checked)
        reply = self.transport.feedback(dict(receipt), checked)
        if reply.get("status") == "error":
            raise_for_wire_error(str(reply.get("error", "Unavailable")), retry=str(reply.get("retry", "none")))
        return dict(reply.get("data") or reply)
