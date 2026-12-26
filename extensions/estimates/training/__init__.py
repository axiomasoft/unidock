"""Trainable classifiers and guarded dataset export for the estimates D12 extension."""

from extensions.estimates.training.attached_bridge import (
    attached_v2_to_training_example,
    train_and_evaluate,
)
from extensions.estimates.training.classifiers import (
    LinearMultiClassHead,
    tokenize_text,
    train_estimate_classifiers,
)
from extensions.estimates.training.dataset import export_training_dataset
from extensions.estimates.training.weights import (
    MANIFEST_FILE,
    WEIGHTS_FILE,
    load_classifier_weights,
    save_classifier_weights,
)

__all__ = [
    "MANIFEST_FILE",
    "WEIGHTS_FILE",
    "LinearMultiClassHead",
    "attached_v2_to_training_example",
    "export_training_dataset",
    "load_classifier_weights",
    "save_classifier_weights",
    "tokenize_text",
    "train_and_evaluate",
    "train_estimate_classifiers",
]
