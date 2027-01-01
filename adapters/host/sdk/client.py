"""High-level host-side D18 client with snapshot pinning and address binding checks."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from typing import Any

from adapters.wire import encode

from .capabilities import validate_capabilities
from .consumers import ResultConsumer
from .content import PartCounts
from .docker import HostTransport
from .errors import (
    AuthorityUnavailableError,
    HostClientError,
    ReceiptConflictError,
    SchemaError,
    TransportLostError,
    raise_for_wire_error,
)
from .manifest import IngestManifestBuilder
from .policy import PolicyHook
from .schemas import (
    _READ_VALIDATOR,
    _RESPONSE_VALIDATOR,
    ValidatedReply,
    _sha256_hex,
    parse_error_details,
    validate_address,
    validate_feedback,
    validate_manifest,
)

DEFAULT_POLL_ATTEMPTS = 300
DEFAULT_POLL_INTERVAL_S = 0.1


class HostClient:
    """High-level host-side D18 client wrapping transport, manifest builder, and policy hook."""

    def __init__(
        self,
        transport: HostTransport,
        *,
        policy: PolicyHook | None = None,
        builder: IngestManifestBuilder | None = None,
        default_poll_attempts: int = DEFAULT_POLL_ATTEMPTS,
        default_poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        default_pending_timeout_s: float | None = None,
    ) -> None:
        self.transport = transport
        self.policy = policy if policy is not None else PolicyHook()
        self.builder = builder if builder is not None else IngestManifestBuilder()
        self.default_poll_attempts = max(1, default_poll_attempts)
        self.default_poll_interval_s = max(0.0, default_poll_interval_s)
        self.default_pending_timeout_s = default_pending_timeout_s

    def capabilities(self) -> dict[str, Any]:
        """Discover the active reader without a manifest, upload or speculative fallback."""
        fetch = getattr(self.transport, "capabilities", None)
        if not callable(fetch):
            raise HostClientError("capabilities_not_supported", code="unsupported")
        reply = fetch()
        if not isinstance(reply, ValidatedReply) or reply.schema_kind != "capabilities":
            reply = validate_capabilities(reply)
        return reply["data"]

    def _validate_ingest_reply(self, reply: Mapping[str, Any]) -> dict[str, Any]:
        if isinstance(reply, ValidatedReply) and reply.schema_kind == "response":
            obj: dict[str, Any] = reply
        else:
            obj = json.loads(encode(dict(reply)))
            errors = list(_RESPONSE_VALIDATOR.iter_errors(obj))
            if errors:
                raise SchemaError(errors[0].message, code="BadSchema")
        if obj["status"] == "error":
            raise_for_wire_error(obj["error"], retry=obj["retry"], details=parse_error_details(obj))
        return obj["data"]

    def _validate_read_reply(self, reply: Mapping[str, Any]) -> dict[str, Any]:
        if isinstance(reply, ValidatedReply) and reply.schema_kind == "read":
            obj: dict[str, Any] = reply
        else:
            obj = json.loads(encode(dict(reply)))
            errors = list(_READ_VALIDATOR.iter_errors(obj))
            if errors:
                raise SchemaError(errors[0].message, code="BadSchema")
        if obj["status"] == "error":
            raise_for_wire_error(obj["error"], retry=obj["retry"], details=parse_error_details(obj))
        if obj["data"].get("state") == "failed" and "error_details" in obj:
            return {**obj["data"], "error_details": obj["error_details"]}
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

    def safe_ingest(self, manifest: Mapping[str, Any], data: bytes) -> dict[str, Any]:
        """Submit ingest and reconcile uncertain outcomes via host.status (zero blind duplicate retry)."""
        try:
            return self.ingest(manifest, data)
        except (TransportLostError, HostClientError) as exc:
            if not isinstance(exc, TransportLostError) and exc.code != "UnknownCommit" and exc.retry != "lookup":
                raise
            recovered = self.recover_receipt(manifest)
            if recovered is not None:
                return recovered
            raise TransportLostError(
                "ingest_absent_after_loss",
                code="Unavailable",
                retry="lookup",
            ) from exc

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

    def _wait_for_page(
        self,
        receipt: Mapping[str, Any],
        *,
        after: Mapping[str, Any] | None,
        limit: int,
        poll_attempts: int | None,
        poll_interval_s: float | None,
        pending_timeout_s: float | None,
    ) -> dict[str, Any]:
        interval = self.default_poll_interval_s if poll_interval_s is None else max(0.0, poll_interval_s)
        timeout = self.default_pending_timeout_s if pending_timeout_s is None else pending_timeout_s
        deadline = (time.monotonic() + timeout) if timeout is not None else None
        max_tries = (
            max(1, poll_attempts)
            if poll_attempts is not None
            else (None if deadline is not None else self.default_poll_attempts)
        )
        attempts = 0
        while True:
            res = self.read_page(receipt, after=after, limit=limit)
            state = res["state"]
            if state == "page":
                return res
            if state == "failed":
                details = parse_error_details({"data": res, "error_details": res.get("error_details")})
                raise HostClientError(res["reason"], code=res["reason"], details=details)
            if state != "pending":
                raise SchemaError(f"unexpected_read_state:{state}", code="BadSchema")
            attempts += 1
            if (max_tries is not None and attempts >= max_tries) or (
                deadline is not None and time.monotonic() >= deadline
            ):
                raise AuthorityUnavailableError("snapshot_pending_timeout", code="Unavailable")
            if interval > 0:
                time.sleep(interval)

    def _read_page_with_retry(
        self,
        receipt: Mapping[str, Any],
        *,
        after: Mapping[str, Any] | None,
        limit: int,
        poll_attempts: int | None,
        poll_interval_s: float | None,
        pending_timeout_s: float | None,
        read_retries: int,
        read_retry_backoff_s: float,
    ) -> dict[str, Any]:
        max_retries = max(0, int(read_retries))
        backoff_s = max(0.0, float(read_retry_backoff_s))
        attempt = 0
        while True:
            try:
                return self._wait_for_page(
                    receipt,
                    after=after,
                    limit=limit,
                    poll_attempts=poll_attempts,
                    poll_interval_s=poll_interval_s,
                    pending_timeout_s=pending_timeout_s,
                )
            except TransportLostError:
                if attempt >= max_retries:
                    raise
                attempt += 1
                if backoff_s > 0:
                    time.sleep(backoff_s * attempt)

    def read_all(
        self,
        receipt: Mapping[str, Any],
        consumer: ResultConsumer,
        *,
        limit: int = 128,
        poll_attempts: int | None = None,
        poll_interval_s: float | None = None,
        pending_timeout_s: float | None = None,
        max_pages: int = 10_000,
        read_retries: int = 2,
        read_retry_backoff_s: float = 0.25,
    ) -> dict[str, Any]:
        after = consumer.load_cursor(receipt)
        pages = 0
        items_count = 0
        counts = PartCounts(resumed=after is not None)
        first_meta: dict[str, Any] | None = None

        while pages < max_pages:
            page_data = self._read_page_with_retry(
                receipt,
                after=after,
                limit=limit,
                poll_attempts=poll_attempts,
                poll_interval_s=poll_interval_s,
                pending_timeout_s=pending_timeout_s,
                read_retries=read_retries,
                read_retry_backoff_s=read_retry_backoff_s,
            )

            meta = {k: page_data[k] for k in ("space", "rev", "snap", "reader", "inventory", "expected", "reason")}
            if "content_summary" in page_data:
                meta["content_summary"] = page_data["content_summary"]
            if first_meta is None:
                first_meta = meta
            if meta != first_meta or meta["rev"] != receipt["rev"]:
                raise ReceiptConflictError("snapshot_changed_mid_read", code="Conflict")

            pages += 1
            part = page_data["part"]
            new_gap = counts.observe(part)
            consumer.on_part(receipt, part)
            if new_gap:
                consumer.on_gap(receipt, part, part["reason"] or "gap")

            for item in page_data["items"]:
                a = item["address"]
                if a["part"] != part["id"] or any(a[k] != page_data[k] for k in ("space", "rev", "snap")):
                    raise ReceiptConflictError("item_address_unbound", code="Conflict")
                self.policy.before_consume(receipt, part, item)
                consumer.on_item(receipt, part, item)
                items_count += 1

            after = page_data["next"]
            if after is None:
                summary = {
                    **meta,
                    **counts.finish(page_data),
                    "pages": pages,
                    "items": items_count,
                    "gaps": counts.gaps,
                }
                consumer.save_cursor(receipt, after)
                consumer.on_complete(receipt, summary)
                return summary
            consumer.save_cursor(receipt, after)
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
