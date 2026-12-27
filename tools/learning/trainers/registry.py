"""Central `TrainerRegistry` feeding CLI, pipeline, sandbox, registry, and readiness tiers."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from tools.learning.trainers.calibrator import ConfidenceCalibratorPlugin
from tools.learning.trainers.critic_v2 import MultiTaskCellCriticV2Plugin
from tools.learning.trainers.l1_lora import PpOcrLoraPlugin
from tools.learning.trainers.protocol import ModelFamilyPlugin
from tools.learning.trainers.tsr_edges import TsrEdgePlugin

_LEGACY_OUTPUT_BY_OPERATION: dict[str, str] = {
    "locate": "box",
    "comma": "probability",
}
_EXTRA_READINESS_TIERS: dict[str, dict[str, int]] = {
    "vlm_lora": {"min_real": 1000, "min_families": 50, "min_synthetic": 0, "min_n_eff": 30},
}


class TrainerRegistry:
    """Registry of `ModelFamilyPlugin` implementations keyed by `family_id` and `processor`."""

    def __init__(self, plugins: Iterable[ModelFamilyPlugin] = ()) -> None:
        self._by_id: dict[str, ModelFamilyPlugin] = {}
        self._by_processor: dict[str, str] = {}
        for plugin in plugins:
            self.register(plugin)

    def register(self, plugin: ModelFamilyPlugin, *, replace: bool = False) -> None:
        spec = plugin.spec
        fid = spec.family_id
        proc = spec.processor
        if not fid or not proc:
            raise ValueError("plugin_requires_family_id_and_processor")
        if not replace and fid in self._by_id:
            raise ValueError(f"duplicate_model_family:{fid}")
        if not replace and proc in self._by_processor and self._by_processor[proc] != fid:
            raise ValueError(f"duplicate_processor:{proc}")
        self._by_id[fid] = plugin
        self._by_processor[proc] = fid

    def resolve_branch_id(self, family_or_processor: str) -> str:
        if family_or_processor in self._by_id:
            return family_or_processor
        if family_or_processor in self._by_processor:
            return self._by_processor[family_or_processor]
        raise ValueError(f"unsupported_model_family:{family_or_processor}")

    def get(self, family_or_processor: str) -> ModelFamilyPlugin | None:
        if family_or_processor in self._by_id:
            return self._by_id[family_or_processor]
        fid = self._by_processor.get(family_or_processor)
        return self._by_id.get(fid) if fid else None

    def require(self, family_or_processor: str) -> ModelFamilyPlugin:
        return self._by_id[self.resolve_branch_id(family_or_processor)]

    def list_ids(self) -> tuple[str, ...]:
        return tuple(self._by_id.keys())

    def all(self) -> tuple[ModelFamilyPlugin, ...]:
        return tuple(self._by_id.values())

    def processor_map(self) -> dict[str, str]:
        return {fid: plugin.spec.processor for fid, plugin in self._by_id.items()}

    def output_by_operation(self) -> dict[str, str]:
        out = dict(_LEGACY_OUTPUT_BY_OPERATION)
        for plugin in self._by_id.values():
            out[plugin.spec.operation] = plugin.spec.output_type
        return out

    def readiness_tiers(self) -> dict[str, dict[str, int]]:
        tiers = {fid: plugin.spec.to_readiness_minimums() for fid, plugin in self._by_id.items()}
        for k, v in _EXTRA_READINESS_TIERS.items():
            tiers.setdefault(k, dict(v))
        return tiers

    def describe_all(self) -> list[dict[str, Any]]:
        return [plugin.spec.to_dict() for plugin in self._by_id.values()]


def default_trainer_registry() -> TrainerRegistry:
    """Return a registry populated with all 4 built-in first-class model family plugins."""
    return TrainerRegistry(
        (
            MultiTaskCellCriticV2Plugin(),
            TsrEdgePlugin(),
            ConfidenceCalibratorPlugin(),
            PpOcrLoraPlugin(),
        )
    )


__all__ = ["TrainerRegistry", "default_trainer_registry"]
