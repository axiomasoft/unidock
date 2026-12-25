"""One child, explicitly bound inputs and CPU only. No project, shell credentials or network."""

import subprocess
import time
from pathlib import Path

from adapters.wire import require, sha

ROOT = Path(__file__).resolve().parents[2]
WORK = ROOT / "target/learning"
TESS_BUILD = ROOT / "target/tesseract"
TESS = TESS_BUILD / "tess/usr"
HERE = ROOT / "tools/learning"
BOX_SHA = "05095500cc08daf07783d6a79fbd7c76659c251dcd4142f3296b883bd97e01bd"
PROCESSOR = {"numbers": "tesseract-numbers", "comma": "keras-comma"}


def isolated(script, mode, out, mounts, timeout=120):
    out.mkdir(mode=0o700)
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
        WORK / "env",
        "/env",
        "--bind",
        out,
        "/out",
        "--chdir",
        "/out",
    ]
    for name in (script, "features.py"):
        cmd.extend(["--ro-bind", HERE / name, "/" + name])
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
    require(proc.returncode == 0, "worker failed: " + str(out / "log"))
    _wall, user, system, rss = (out / "resources").read_text().split()
    return {
        "wall_s": round(time.monotonic() - start, 4),
        "cpu_s": round(float(user) + float(system), 4),
        "peak_kib": int(rss),
        "usd8": 0,
        "hardware_cost": None,
    }


def train(branch, dataset, out, base=None, *, authority):
    require(branch in PROCESSOR, "branch")
    manifest = authority.open(dataset)
    require(manifest["processor"] == PROCESSOR[branch], "scope")
    require(any(r["split"] == "train" for r in manifest["rows"]), "empty train")
    mounts = [(dataset, "/data")]
    if branch == "numbers":
        box = WORK / "tesstrain/generate_line_box.py"
        require(sha(box.read_bytes()) == BOX_SHA, "tesstrain SHA")
        mounts.extend(
            [
                (TESS / "bin", "/tess/bin"),
                (TESS / "lib", "/tess/lib"),
                (box, "/box.py"),
                (base, "/base/rus.traineddata"),
                (
                    TESS / "share/tesseract-ocr/5/tessdata/configs/lstm.train",
                    "/base/configs/lstm.train",
                ),
            ]
        )
    return isolated("train.py", branch, out, mounts, timeout=360)


def infer(op, model_dir, inputs, out, *, tess=False, timeout=120):
    mounts = [(model_dir, "/model"), (inputs, "/inputs")]
    if tess:
        mounts.extend([(TESS / "bin", "/tess/bin"), (TESS / "lib", "/tess/lib")])
    return isolated("infer.py", op, out, mounts, timeout=timeout)
