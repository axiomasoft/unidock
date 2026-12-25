"""One child, explicitly bound inputs and CPU only. No project, shell credentials or network."""

import subprocess
import time
from pathlib import Path

from adapters.wire import require, sha

ROOT = Path(__file__).resolve().parents[2]
WORK = ROOT / "target/learning"
TESS_BUILD = ROOT / "target/e05"
TESS = TESS_BUILD / "tess/usr"
HERE = ROOT / "tools/learning"
BOX_SHA = "05095500cc08daf07783d6a79fbd7c76659c251dcd4142f3296b883bd97e01bd"
PROCESSOR = {
    "numbers": "tesseract-numbers",
    "comma": "keras-comma",
    "tsr_edges": "tsr-edge-classifier",
}


def resolve_runtime_paths(
    *,
    env_dir: Path | str | None = None,
    tess_dir: Path | str | None = None,
    tesstrain_dir: Path | str | None = None,
    require_existing: bool = True,
) -> dict[str, Path]:
    """Resolves pinned learning venv, CPU Tesseract, and tesstrain directories."""

    def _pick(explicit: Path | str | None, candidates: tuple[Path, ...], label: str) -> Path:
        if explicit is not None:
            p = Path(explicit)
            if require_existing and not p.exists():
                raise FileNotFoundError(f"missing {label}: {p}")
            return p
        for cand in candidates:
            if cand.exists():
                return cand
        if require_existing:
            raise FileNotFoundError(f"missing {label}: checked {[str(c) for c in candidates]}")
        return candidates[0]

    resolved_env = _pick(env_dir, (WORK / "env", ROOT / "target/08/env"), "learning python env")
    resolved_tess = _pick(
        tess_dir,
        (TESS, ROOT / "target/tesseract/tess/usr"),
        "tesseract runtime",
    )
    resolved_tesstrain = _pick(
        tesstrain_dir,
        (WORK / "tesstrain", ROOT / "target/08/tesstrain"),
        "tesstrain directory",
    )
    return {
        "env_dir": resolved_env,
        "tess_dir": resolved_tess,
        "tesstrain_dir": resolved_tesstrain,
    }


def isolated(script, mode, out, mounts, timeout=120, *, env_dir=None):
    out.mkdir(mode=0o700)
    resolved_env = Path(env_dir) if env_dir is not None else resolve_runtime_paths(require_existing=False)["env_dir"]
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
        "--tmpfs",
        "/tmp",
        "--ro-bind",
        resolved_env,
        "/env",
        "--bind",
        out,
        "/out",
        "--chdir",
        "/out",
    ]
    for name in (script, "features.py", "tsr_edge_trainer.py"):
        p = HERE / name
        if p.is_file():
            cmd.extend(["--ro-bind", p, "/" + name])
    for src, dst in mounts:
        cmd.extend(["--ro-bind", src, dst])
    env = {
        "PATH": "/tess/bin:/usr/bin",
        "LANG": "C.UTF-8",
        "HOME": "/tmp",
        "LD_LIBRARY_PATH": "/tess/lib/x86_64-linux-gnu",
        "OMP_THREAD_LIMIT": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "TF_NUM_INTRAOP_THREADS": "1",
        "TF_NUM_INTEROP_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        "CUDA_VISIBLE_DEVICES": "-1",
        "TF_ENABLE_ONEDNN_OPTS": "0",
        "TESSDATA_PREFIX": "/base",
    }
    cmd.extend(
        [
            "/usr/bin/time",
            "-o",
            "/out/resources",
            "-f",
            "%e %U %S %M",
            "/env/bin/python",
            "-B",
            "/" + script,
            mode,
        ]
    )
    start = time.monotonic()
    with (out / "log").open("wb") as log:
        proc = subprocess.run(
            cmd,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
        )
    if proc.returncode != 0:
        tail = ""
        log_path = out / "log"
        if log_path.is_file():
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-1200:].strip()
        detail = f"worker failed: {log_path}" + (f"\n{tail}" if tail else "")
        raise ValueError(detail)
    _wall, user, system, rss = (out / "resources").read_text().split()
    return {
        "wall_s": round(time.monotonic() - start, 4),
        "cpu_s": round(float(user) + float(system), 4),
        "peak_kib": int(rss),
        "usd8": 0,
        "hardware_cost": None,
    }


def train(
    branch,
    dataset,
    out,
    base=None,
    *,
    authority,
    env_dir=None,
    tess_dir=None,
    tesstrain_dir=None,
):
    require(branch in PROCESSOR, "branch")
    manifest = authority.open(dataset)
    require(manifest["processor"] == PROCESSOR[branch], "scope")
    require(any(r["split"] == "train" for r in manifest["rows"]), "empty train")
    paths = resolve_runtime_paths(
        env_dir=env_dir,
        tess_dir=tess_dir,
        tesstrain_dir=tesstrain_dir,
        require_existing=False,
    )
    mounts = [(dataset, "/data")]
    if branch == "numbers":
        require(base is not None, "base traineddata required")
        box = paths["tesstrain_dir"] / "generate_line_box.py"
        require(sha(box.read_bytes()) == BOX_SHA, "tesstrain SHA")
        tess_usr = paths["tess_dir"]
        mounts.extend(
            [
                (tess_usr / "bin", "/tess/bin"),
                (tess_usr / "lib", "/tess/lib"),
                (box, "/box.py"),
                (base, "/base/rus.traineddata"),
                (
                    tess_usr / "share/tesseract-ocr/5/tessdata/configs/lstm.train",
                    "/base/configs/lstm.train",
                ),
            ]
        )
    return isolated("train.py", branch, out, mounts, timeout=360, env_dir=paths["env_dir"])


def infer(op, model_dir, inputs, out, *, tess=False, timeout=120, env_dir=None, tess_dir=None):
    paths = resolve_runtime_paths(env_dir=env_dir, tess_dir=tess_dir, require_existing=False)
    mounts = [(model_dir, "/model"), (inputs, "/inputs")]
    if tess:
        tess_usr = paths["tess_dir"]
        mounts.extend([(tess_usr / "bin", "/tess/bin"), (tess_usr / "lib", "/tess/lib")])
    return isolated("infer.py", op, out, mounts, timeout=timeout, env_dir=paths["env_dir"])
