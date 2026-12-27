"""First-class model family plugin registry for tools/learning."""

from __future__ import annotations

from tools.learning.trainers.calibrator import CALIBRATOR_SPEC, ConfidenceCalibratorPlugin
from tools.learning.trainers.critic_v2 import CRITIC_V2_SPEC, MultiTaskCellCriticV2Plugin
from tools.learning.trainers.l1_lora import L1_LORA_SPEC, PpOcrLoraPlugin
from tools.learning.trainers.protocol import ModelFamilyPlugin
from tools.learning.trainers.registry import TrainerRegistry, default_trainer_registry
from tools.learning.trainers.tsr_edges import TSR_EDGES_SPEC, TsrEdgePlugin

__all__ = [
    "CALIBRATOR_SPEC",
    "CRITIC_V2_SPEC",
    "L1_LORA_SPEC",
    "TSR_EDGES_SPEC",
    "ConfidenceCalibratorPlugin",
    "ModelFamilyPlugin",
    "MultiTaskCellCriticV2Plugin",
    "PpOcrLoraPlugin",
    "TrainerRegistry",
    "TsrEdgePlugin",
    "default_trainer_registry",
]
