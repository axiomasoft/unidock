"""Two-contour isolation: Contour A (CPU `bwrap`) and Contour B (air-gapped GPU container)."""

from __future__ import annotations

import hashlib
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from adapters.wire import require
from tools.learning.trainers.registry import default_trainer_registry

ROOT = Path(__file__).resolve().parents[2]
WORK = ROOT / "target/learning"
HERE = ROOT / "tools/learning"
DEFAULT_TMPFS_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_AS_BYTES = 2 * 1024 * 1024 * 1024
DEFAULT_MAX_FSIZE_BYTES = 256 * 1024 * 1024
PROCESSOR: dict[str, str] = default_trainer_registry().processor_map()


def resolve_runtime_paths(
    *,
    env_dir: Path | str | None = None,
    tess_dir: Path | str | None = None,
    require_existing: bool = True,
    allow_system_python: bool = False,
) -> dict[str, Path]:
    """Resolve pinned learning python environment (fail closed unless allow_system_python=True)."""
    if env_dir is not None:
        resolved_env = Path(env_dir)
        if resolved_env == Path("/usr") and not allow_system_python:
            raise ValueError("system_python_forbidden_without_explicit_opt_in")
        if require_existing and not resolved_env.exists():
            raise FileNotFoundError(f"missing_pinned_learning_env:{resolved_env}")
    else:
        import os

        from tools.learning.layout import ENV_LEARNING_VENV

        env_override = os.environ.get(ENV_LEARNING_VENV, "").strip()
        cand = Path(env_override) if env_override else (WORK / "env")
        if cand.exists():
            resolved_env = cand
        elif allow_system_python:
            # Prefer the active interpreter prefix (e.g. CI setup-python/venv) so bwrap
            # sees the caller's installed packages while staying strictly isolated.
            prefix = Path(sys.prefix)
            resolved_env = prefix if prefix != Path("/usr") and (prefix / "bin" / "python").is_file() else Path("/usr")
        else:
            raise FileNotFoundError(
                f"missing_pinned_learning_env:{cand} (build venv via engines/learning/setup_cpu_env.sh or pass allow_system_python=True)"
            )

    resolved_tess = Path(tess_dir) if tess_dir is not None else ROOT / "target/tesseract/tess/usr"
    return {
        "env_dir": resolved_env,
        "tess_dir": resolved_tess,
    }


def _build_bwrap_cmd(
    *,
    module: str,
    args: list[str] | tuple[str, ...],
    out: Path,
    mounts: list[tuple[Path, str]],
    resolved_env: Path,
    timeout: int,
    tmpfs_size_bytes: int,
    max_as_bytes: int | None,
    max_fsize_bytes: int | None,
) -> list[str]:
    use_system_py = resolved_env == Path("/usr")
    py_bin = "/usr/bin/python3" if use_system_py else "/env/bin/python"
    cmd = [
        "bwrap",
        "--unshare-all",
        "--cap-drop",
        "ALL",
        "--hostname",
        "sandbox",
        "--die-with-parent",
        "--new-session",
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
    ]
    if tmpfs_size_bytes > 0:
        cmd.extend(["--size", str(int(tmpfs_size_bytes)), "--tmpfs", "/tmp"])  # noqa: S108  # bwrap container tmpfs
    else:
        cmd.extend(["--tmpfs", "/tmp"])  # noqa: S108  # bwrap container tmpfs
    cmd.extend(
        [
            "--ro-bind",
            str(ROOT / "adapters"),
            "/app/adapters",
            "--ro-bind",
            str(ROOT / "schemas"),
            "/app/schemas",
            "--ro-bind",
            str(ROOT / "tools"),
            "/app/tools",
            "--ro-bind",
            str(ROOT / "engines"),
            "/app/engines",
            "--bind",
            str(out),
            "/out",
            "--chdir",
            "/app",
        ]
    )
    if not use_system_py:
        cmd.extend(["--ro-bind", str(resolved_env), "/env"])
        if str(resolved_env) != "/env":
            cmd.extend(["--ro-bind", str(resolved_env), str(resolved_env)])
    for src, dst in mounts:
        cmd.extend(["--ro-bind", str(src), dst])

    exec_args: list[str] = [py_bin, "-B", "-m", module, *args]
    if Path("/usr/bin/prlimit").is_file() and (max_as_bytes or max_fsize_bytes or timeout > 0):
        prlimit_cmd = ["/usr/bin/prlimit"]
        if max_as_bytes:
            prlimit_cmd.append(f"--as={int(max_as_bytes)}")
        if max_fsize_bytes:
            prlimit_cmd.append(f"--fsize={int(max_fsize_bytes)}")
        if timeout > 0:
            prlimit_cmd.append(f"--cpu={int(timeout)}")
        prlimit_cmd.append("--")
        exec_args = [*prlimit_cmd, *exec_args]
    cmd.extend(["/usr/bin/time", "-o", "/out/resources", "-f", "%e %U %S %M", *exec_args])
    return cmd


def run_module(
    module: str,
    args: list[str] | tuple[str, ...],
    out: Path,
    mounts: list[tuple[Path, str]],
    timeout: int = 120,
    *,
    env_dir: Path | None = None,
    allow_system_python: bool = False,
    tmpfs_size_bytes: int = DEFAULT_TMPFS_BYTES,
    max_as_bytes: int | None = DEFAULT_MAX_AS_BYTES,
    max_fsize_bytes: int | None = DEFAULT_MAX_FSIZE_BYTES,
) -> dict[str, Any]:
    """Execute `python3 -B -m <module> *args` strictly on CPU inside `bwrap` with bounded caps."""
    out.mkdir(parents=True, mode=0o700, exist_ok=True)
    paths = resolve_runtime_paths(
        env_dir=env_dir,
        require_existing=True,
        allow_system_python=allow_system_python,
    )
    resolved_env = paths["env_dir"]
    cmd = _build_bwrap_cmd(
        module=module,
        args=args,
        out=out,
        mounts=mounts,
        resolved_env=resolved_env,
        timeout=timeout,
        tmpfs_size_bytes=tmpfs_size_bytes,
        max_as_bytes=max_as_bytes,
        max_fsize_bytes=max_fsize_bytes,
    )
    env = {
        "PATH": "/tess/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "HOME": "/tmp",  # noqa: S108  # bwrap container-internal HOME
        "PYTHONPATH": "/app",
        "LD_LIBRARY_PATH": "/env/lib" if resolved_env != Path("/usr") else "",
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
        "OMP_THREAD_LIMIT": "1",
        "CUDA_VISIBLE_DEVICES": "-1",
        "PYTHONHASHSEED": "20261224",
    }
    start = time.monotonic()
    with (out / "log").open("wb") as log:
        proc = subprocess.run(cmd, env=env, stdout=log, stderr=subprocess.STDOUT, timeout=timeout, check=False)  # noqa: S603
    if proc.returncode != 0:
        tail = (out / "log").read_text(encoding="utf-8", errors="replace")[-1200:].strip()
        raise ValueError(f"worker failed: {out / 'log'}" + (f"\n{tail}" if tail else ""))
    _wall, user, system, rss = (out / "resources").read_text(encoding="utf-8").split()
    return {
        "contour": "A",
        "wall_s": round(time.monotonic() - start, 4),
        "cpu_s": round(float(user) + float(system), 4),
        "peak_kib": int(rss),
        "usd8": 0,
        "hardware_cost": None,
    }


def isolated(
    script: str,
    mode: str,
    out: Path,
    mounts: list[tuple[Path, str]],
    timeout: int = 120,
    *,
    env_dir: Path | None = None,
    allow_system_python: bool = False,
) -> dict[str, Any]:
    """Execute a tools.learning module strictly on CPU inside `bwrap` (no root .py mounts)."""
    module = f"tools.learning.{Path(script).stem}"
    return run_module(
        module,
        [mode],
        out,
        mounts,
        timeout=timeout,
        env_dir=env_dir,
        allow_system_python=allow_system_python,
    )


def train(
    branch: str,
    dataset: Path,
    out: Path,
    base: Path | None = None,
    *,
    authority: Any,
    env_dir: Path | None = None,
    tess_dir: Path | None = None,
    allow_system_python: bool = False,
    processor_override: str | None = None,
) -> dict[str, Any]:
    """Run Contour A CPU `bwrap` training after re-checking authority & cohort scope."""
    del tess_dir
    expected_processor = processor_override or PROCESSOR.get(branch)
    require(bool(expected_processor), "branch")
    manifest = authority.open(dataset)
    require(manifest["processor"] == expected_processor, "scope")
    require(any(r["split"] == "train" for r in manifest["rows"]), "empty train")
    mounts = [(dataset, "/data")]
    if base is not None:
        base_path = Path(base)
        base_dir = base_path if base_path.is_dir() else base_path.parent
        if base_dir.is_dir():
            mounts.append((base_dir, "/base"))
    return isolated(
        "train.py",
        branch,
        out,
        mounts,
        timeout=360,
        env_dir=env_dir,
        allow_system_python=allow_system_python,
    )


def verify_bit_exact_contour_a(
    branch: str,
    dataset: Path,
    work_dir: Path,
    *,
    authority: Any,
    artifact_name: str = "critic_v2.weights.bin",
    env_dir: Path | None = None,
    allow_system_python: bool = False,
) -> dict[str, Any]:
    """Run Contour A twice and verify bit-identical SHA-256 of the produced artifact."""
    out1 = work_dir / "run1"
    out2 = work_dir / "run2"
    r1 = train(branch, dataset, out1, authority=authority, env_dir=env_dir, allow_system_python=allow_system_python)
    r2 = train(branch, dataset, out2, authority=authority, env_dir=env_dir, allow_system_python=allow_system_python)
    h1 = hashlib.sha256((out1 / artifact_name).read_bytes()).hexdigest()
    h2 = hashlib.sha256((out2 / artifact_name).read_bytes()).hexdigest()
    require(h1 == h2, "contour_a_non_deterministic")
    return {"bit_exact": True, "sha256": h1, "run1": r1, "run2": r2}


def build_contour_b_gpu_command(
    base_v0_dir: Path | str,
    dataset_dir: Path | str,
    out_dir: Path | str,
    *,
    image: str = "unidock-train-gpu:local",
    rank: int = 8,
    use_rslora: bool = True,
    ctc_backward_device: str = "cpu",
    parent_lineage: str = "pp-ocrv6-v0",
) -> list[str]:
    """Construct air-gapped Contour B GPU container command (`--network=none`, CDI, fresh LoRA from v0)."""
    if "lora" in parent_lineage.lower():
        raise ValueError("lora_on_lora_forbidden")
    if rank not in (8, 16):
        raise ValueError(f"unsupported_lora_rank:{rank}")
    if not use_rslora:
        raise ValueError("rslora_required")
    if ctc_backward_device not in ("cpu", "ar_nrtr"):
        raise ValueError(f"unsupported_ctc_backward:{ctc_backward_device}")
    return [
        "docker",
        "run",
        "--rm",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--device=nvidia.com/gpu=all",
        "-e",
        "CUBLAS_WORKSPACE_CONFIG=:4096:8",
        "-e",
        "CUDNN_DETERMINISTIC=1",
        "-e",
        "PYTHONHASHSEED=20261224",
        "-e",
        f"CTC_BACKWARD_DEVICE={ctc_backward_device}",
        "-e",
        "HF_HUB_OFFLINE=1",
        "-v",
        f"{Path(base_v0_dir).resolve()}:/base:ro",
        "-v",
        f"{Path(dataset_dir).resolve()}:/data:ro",
        "-v",
        f"{Path(out_dir).resolve()}:/out",
        image,
        "--branch",
        "l1_lora",
        "--rank",
        str(rank),
        "--rslora",
        "--ctc-backward",
        ctc_backward_device,
    ]


def infer(
    op: str,
    model_dir: Path,
    inputs: Path,
    out: Path,
    *,
    tess: bool = False,
    timeout: int = 120,
    env_dir: Path | None = None,
    tess_dir: Path | None = None,
    allow_system_python: bool = False,
) -> dict[str, Any]:
    paths = resolve_runtime_paths(
        env_dir=env_dir,
        tess_dir=tess_dir,
        require_existing=True,
        allow_system_python=allow_system_python,
    )
    mounts = [(model_dir, "/model"), (inputs, "/inputs")]
    if tess:
        tess_usr = paths["tess_dir"]
        mounts.extend([(tess_usr / "bin", "/tess/bin"), (tess_usr / "lib", "/tess/lib")])
    return isolated(
        "infer.py",
        op,
        out,
        mounts,
        timeout=timeout,
        env_dir=paths["env_dir"],
        allow_system_python=allow_system_python,
    )
