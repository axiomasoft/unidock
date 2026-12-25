"""Fail-closed narrowing policy hooks for D18 host client operations."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .errors import PolicyDeniedError


class PolicyHook:
    """Fail-closed narrowing hook. Subclasses can only restrict or explicitly allow actions."""

    def before_ingest(self, manifest: Mapping[str, Any]) -> None:
        raise PolicyDeniedError("ingest_denied_by_default_policy", code="Denied")

    def before_read(self, receipt: Mapping[str, Any], query: Mapping[str, Any]) -> None:
        raise PolicyDeniedError("read_denied_by_default_policy", code="Denied")

    def before_consume(
        self,
        receipt: Mapping[str, Any],
        part: Mapping[str, Any],
        item: Mapping[str, Any],
    ) -> None:
        raise PolicyDeniedError("consume_denied_by_default_policy", code="Denied")

    def before_feedback(self, receipt: Mapping[str, Any], payload: Mapping[str, Any]) -> None:
        raise PolicyDeniedError("feedback_denied_by_default_policy", code="Denied")


class AllowAllPolicyHook(PolicyHook):
    """Explicit opt-in hook for isolated tests or trusted single-owner hosts."""

    def before_ingest(self, manifest: Mapping[str, Any]) -> None:
        return None

    def before_read(self, receipt: Mapping[str, Any], query: Mapping[str, Any]) -> None:
        return None

    def before_consume(
        self,
        receipt: Mapping[str, Any],
        part: Mapping[str, Any],
        item: Mapping[str, Any],
    ) -> None:
        return None

    def before_feedback(self, receipt: Mapping[str, Any], payload: Mapping[str, Any]) -> None:
        return None


class AllowlistPolicyHook(PolicyHook):
    """Default-deny policy restricting allowed ACLs, occurrences, and origin chains."""

    def __init__(
        self,
        *,
        allowed_acls: Sequence[str] = ("acl",),
        allow_direct: bool = True,
        allowed_paths: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        allow_read: bool = True,
        allow_feedback: bool = True,
    ) -> None:
        self.allowed_acls = frozenset(allowed_acls)
        self.allow_direct = allow_direct
        self.allowed_paths = {
            occ: [dict(step) for step in chain]
            for occ, chain in (allowed_paths or {}).items()
        }
        self.allow_read = allow_read
        self.allow_feedback = allow_feedback

    def before_ingest(self, manifest: Mapping[str, Any]) -> None:
        if manifest.get("acl") not in self.allowed_acls:
            raise PolicyDeniedError(f"acl_not_allowed:{manifest.get('acl')}", code="Denied")
        occ = manifest.get("external", {}).get("occurrence")
        origin = manifest.get("origin", [])
        if occ == "direct":
            if not self.allow_direct or origin:
                raise PolicyDeniedError("direct_ingest_denied", code="Denied")
            return
        expected = self.allowed_paths.get(occ)
        if expected is None or expected != origin:
            raise PolicyDeniedError(f"occurrence_path_denied:{occ}", code="Denied")

    def before_read(self, receipt: Mapping[str, Any], query: Mapping[str, Any]) -> None:
        if not self.allow_read or not receipt.get("replica_alive", False):
            raise PolicyDeniedError("read_denied", code="Denied")

    def before_consume(
        self,
        receipt: Mapping[str, Any],
        part: Mapping[str, Any],
        item: Mapping[str, Any],
    ) -> None:
        if not self.allow_read:
            raise PolicyDeniedError("consume_denied", code="Denied")

    def before_feedback(self, receipt: Mapping[str, Any], payload: Mapping[str, Any]) -> None:
        if not self.allow_feedback:
            raise PolicyDeniedError("feedback_denied", code="Denied")
