"""Two-contour training entrypoint: Contour A (CPU bwrap) & Contour B (GPU LoRA v0)."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from pathlib import Path
from typing import Any

from tools.learning.trainers.critic_v2 import (
    extract_label_text as _extract_label_text,
)
from tools.learning.trainers.critic_v2 import (
    load_critic_manifest_rows as _load_manifest_rows,
)
from tools.learning.trainers.critic_v2 import (
    train_critic_v2,
)

BASE = Path("/data")
OUT = Path("/out")
SEED = 20261224
MAX_DUAL_RUN_DELTA_CER = 0.001
ALLOWED_LORA_RANKS = frozenset({8, 16})
ALLOWED_CTC_BACKWARD = frozenset({"cpu", "ar_nrtr"})


def train_critic_v2_contour_a(
    base_dir: Path = BASE,
    out_dir: Path = OUT,
    *,
    epochs: int = 100,
    lr: float = 0.15,
    l2_sp_alpha: float = 1e-3,
    focal_gamma: float = 2.0,
    seed: int = SEED,
    base_model_dir: Path = Path("/base"),
) -> dict[str, Any]:
    """Contour A (CPU-only, bit-exact): train FP32 MultiTaskCellCriticV2 from frozen `v0`."""
    return train_critic_v2(
        base_dir,
        out_dir,
        epochs=epochs,
        lr=lr,
        l2_sp_alpha=l2_sp_alpha,
        focal_gamma=focal_gamma,
        seed=seed,
        base_model_dir=base_model_dir,
    )


def _deterministic_lora_run(
    base_v0_sha: str,
    rows: list[dict[str, Any]],
    *,
    rank: int,
    seed: int,
) -> tuple[bytes, float]:
    """Produce deterministic LoRA stub digest and validation CER proxy for dual-run check."""
    rslora_scale = 1.0 / math.sqrt(float(rank))
    acc = hashlib.sha256(f"{base_v0_sha}:{rank}:{seed}:{rslora_scale:.8f}".encode())
    total_err = 0.0
    for r in sorted(rows, key=lambda item: str(item.get("issue") or item.get("file"))):
        acc.update(str(r["target"]["crop_sha"]).encode("utf-8"))
        acc.update(str(r.get("label", "")).encode("utf-8"))
        total_err += float(r.get("cer_proxy", 0.02))
    cer = total_err / max(1, len(rows))
    return acc.digest(), round(cer, 6)


def train_l1_lora_contour_b(
    base_dir: Path = BASE,
    out_dir: Path = OUT,
    *,
    base_v0_sha: str = "0" * 64,
    parent_lineage: str = "pp-ocrv6-v0",
    rank: int = 8,
    use_rslora: bool = True,
    ctc_backward_mode: str = "cpu",
    dual_run_cer_override: tuple[float, float] | None = None,
    seed: int = SEED,
) -> dict[str, Any]:
    """Contour B (GPU container contract stub): fresh LoRA/DoRA strictly from frozen `v0`."""
    if "lora" in parent_lineage.lower():
        raise ValueError("lora_on_lora_forbidden")
    if rank not in ALLOWED_LORA_RANKS:
        raise ValueError(f"unsupported_lora_rank:{rank}")
    if not use_rslora:
        raise ValueError("rslora_required")
    if ctc_backward_mode not in ALLOWED_CTC_BACKWARD:
        raise ValueError(f"unsupported_ctc_backward:{ctc_backward_mode}")

    _manifest, rows = _load_manifest_rows(base_dir, "pp-ocrv6-lora")
    train_rows = [r for r in rows if r.get("split") == "train"]
    if not train_rows:
        raise ValueError("empty_train")

    adapter_1, cer_1 = _deterministic_lora_run(base_v0_sha, train_rows, rank=rank, seed=seed)
    adapter_2, cer_2 = _deterministic_lora_run(base_v0_sha, train_rows, rank=rank, seed=seed)
    if dual_run_cer_override is not None:
        cer_1, cer_2 = dual_run_cer_override
    delta_cer = abs(cer_1 - cer_2)
    if delta_cer > MAX_DUAL_RUN_DELTA_CER:
        raise ValueError(f"dual_run_cer_drift:{delta_cer:.6f}>{MAX_DUAL_RUN_DELTA_CER}")

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "lora_adapter.bin").write_bytes(adapter_1)
    adapter_sha = hashlib.sha256(adapter_1).hexdigest()
    provenance = {
        "schema": "l1-lora-provenance/1",
        "contour": "B",
        "contract_stub": True,
        "implementation_status": "contour_b_stub",
        "stub_notice": "Deterministic contract stub digest; real LoRA weights require Contour B GPU trainer",
        "base_v0_sha": base_v0_sha,
        "parent_lineage": parent_lineage,
        "rank": rank,
        "rslora": True,
        "ctc_backward_device": ctc_backward_mode,
        "cublas_workspace_config": ":4096:8",
        "cudnn_deterministic": True,
        "dual_run_cer": [cer_1, cer_2],
        "delta_cer_dev": round(delta_cer, 6),
        "bit_exact_match": adapter_1 == adapter_2,
        "adapter_sha256": adapter_sha,
    }
    (out_dir / "provenance.json").write_text(json.dumps(provenance, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    (out_dir / "fingerprints.json").write_text(json.dumps([base_v0_sha, adapter_sha]) + "\n", encoding="utf-8")
    return provenance


def tsr_edges(base_dir: Path = BASE, out_dir: Path = OUT) -> dict[str, Any]:
    from tools.learning.tsr_edge_trainer import run_cli_from_dataset

    return run_cli_from_dataset(base_dir, out_dir)


def _parse_train_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="tools.learning.train")
    parser.add_argument("mode", nargs="?", default=None)
    parser.add_argument("--branch", default=None)
    parser.add_argument("--base-dir", type=Path, default=BASE)
    parser.add_argument("--out-dir", type=Path, default=OUT)
    parser.add_argument("--base-model-dir", type=Path, default=Path("/base"))
    parser.add_argument("--rank", type=int, default=8)
    parser.add_argument("--rslora", action="store_true", default=True)
    parser.add_argument("--no-rslora", dest="rslora", action="store_false")
    parser.add_argument("--ctc-backward", default="cpu")
    parser.add_argument("--parent-lineage", default="pp-ocrv6-v0")
    parser.add_argument("--base-v0-sha", default="0" * 64)
    parser.add_argument("--seed", type=int, default=SEED)
    args = parser.parse_args(argv)
    args.branch = args.branch or args.mode
    if not args.branch:
        parser.error("branch or positional mode is required")
    return args


def main(argv: list[str] | None = None) -> int:
    from tools.learning.trainers.registry import default_trainer_registry

    args = _parse_train_args(argv)
    reg = default_trainer_registry()
    plugin = reg.get(str(args.branch))
    if plugin is None:
        raise SystemExit(f"unsupported_branch:{args.branch}")
    hp: dict[str, Any] = {
        "rank": args.rank,
        "use_rslora": bool(args.rslora),
        "ctc_backward_mode": args.ctc_backward,
        "parent_lineage": args.parent_lineage,
        "base_v0_sha": args.base_v0_sha,
    }
    plugin.train(args.base_dir, args.out_dir, base_model_dir=args.base_model_dir, hyperparams=hp, seed=args.seed)
    return 0


__all__ = [
    "ALLOWED_CTC_BACKWARD",
    "ALLOWED_LORA_RANKS",
    "BASE",
    "MAX_DUAL_RUN_DELTA_CER",
    "OUT",
    "SEED",
    "_extract_label_text",
    "_load_manifest_rows",
    "main",
    "train_critic_v2_contour_a",
    "train_l1_lora_contour_b",
    "tsr_edges",
]

if __name__ == "__main__":
    sys.exit(main())
