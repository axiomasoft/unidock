"""Thin backward-compatibility wrapper delegating to AgentFacade-backed ocr_summary_agent."""

from __future__ import annotations

from typing import Any

from adapters.providers.schemas import load_schema
from benchmarks.ocr.ocr_summary_agent import (
    build_agent_facade_for_benchmark,
    call_agent_transcribe,
    run_agent_escalation,
)
from benchmarks.ocr.ocr_summary_agent import (
    crop_control_300dpi as _crop_control_300dpi,
)

AGY_SCHEMA = load_schema("providers/v1/cell-transcribe.json")[0]


def _unwrap_agy_value(val: Any) -> Any:
    return val


def _call_agy(bundle: Any, work_dir: Any = None, *, profile_id: str | None = None):
    del work_dir
    facade = build_agent_facade_for_benchmark(profile_id=profile_id, max_calls=1)
    artifact = bundle.to_artifact() if hasattr(bundle, "to_artifact") else bundle
    val, status, secs, _prov = call_agent_transcribe(facade, artifact, profile_id=profile_id)
    return val, status, secs


def run_agy_escalation(*args: Any, max_agy: int = 8, **kwargs: Any):
    return run_agent_escalation(*args, max_calls=max_agy, **kwargs)


__all__ = [
    "AGY_SCHEMA",
    "_call_agy",
    "_crop_control_300dpi",
    "_unwrap_agy_value",
    "run_agy_escalation",
]
