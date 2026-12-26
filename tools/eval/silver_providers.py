"""Draft provider protocols and AgentFacade-backed silver draft provider."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol


class VisionDraftProvider(Protocol):
    def draft_pages(self, source_sha: str, page_images: Sequence[Any]) -> list[dict[str, Any]]: ...


class Arbiter(Protocol):
    def resolve(self, discrepancy: Mapping[str, Any]) -> dict[str, Any]: ...


class AgentDraftProvider:
    """Generic silver draft provider delegating to AgentFacade + SelectionPolicy."""

    def __init__(
        self,
        facade: Any,
        parser: Callable[[dict[str, Any], int], dict[str, Any]],
        *,
        task_id: str = "visual_page_extract",
        profile_id: str | None = None,
        exclude_model_families: frozenset[str] = frozenset(),
    ) -> None:
        self.facade = facade
        self.parser = parser
        self.task_id = task_id
        self.profile_id = profile_id
        self.exclude_model_families = exclude_model_families
        self.last_provenance: dict[str, Any] | None = None

    def draft_pages(self, source_sha: str, page_images: Sequence[Any]) -> list[dict[str, Any]]:
        from adapters.providers.models import SelectionPolicy

        pages: list[dict[str, Any]] = []
        total = len(page_images)
        for idx, artifact in enumerate(page_images, 1):
            media = artifact.to_artifact() if hasattr(artifact, "to_artifact") else artifact
            resp = self.facade.execute(
                self.task_id,
                media,
                variables={"doc_code": source_sha[:12], "page_no": idx, "total_pages": total},
                constraints=SelectionPolicy(
                    preferred_profile=self.profile_id,
                    exclude_model_families=self.exclude_model_families,
                ),
            )
            if not resp.ok or resp.data is None:
                raise RuntimeError(f"silver_draft_failed:page_{idx}:{resp.status}")
            if resp.provenance is not None:
                self.last_provenance = resp.provenance.to_dict()
            pages.append(self.parser(dict(resp.data), idx))
        return pages


class AgyNeonDraftProvider:
    """Backward-compatible wrapper delegating silver draft creation to an injected adapter."""

    def __init__(self, agy_adapter: Any, parser: Callable[[dict[str, Any], int], dict[str, Any]]) -> None:
        self.agy_adapter = agy_adapter
        self.parser = parser

    def draft_pages(self, source_sha: str, page_images: Sequence[Any]) -> list[dict[str, Any]]:
        pages: list[dict[str, Any]] = []
        for idx, bundle in enumerate(page_images, 1):
            res = self.agy_adapter.run_bundle(bundle)
            if res.status != "OK":
                raise RuntimeError(f"silver_draft_failed:page_{idx}:{res.status}")
            pages.append(self.parser(dict(res.observations[0]), idx))
        return pages
