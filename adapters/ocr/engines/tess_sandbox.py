"""Restrict a one-shot Tesseract process in the read-only CPU image."""

from pathlib import Path

from adapters.ocr.engines.tess_profile import ACTIVE, ROOT, TESS, TSV, TSV_SHA, verify

FILTER_SHA = "ac5f8779ae7c0906f4766fd9e67d3772e5d2918208a2521fc5f81fabf3917d78"


def isolated_command(cmd, lang):
    """No user namespaces or extra container capabilities. Failure to isolate is fatal."""
    model = ACTIVE.model(lang)
    binary = TESS / "bin/tesseract"
    libs = TESS / "lib/x86_64-linux-gnu"
    args = [
        "/usr/bin/time",
        "-f",
        "rss=%M",
        "/usr/bin/setpriv",
        "--no-new-privs",
        "--pdeathsig=KILL",
        "--landlock-access",
        "fs",
        "--seccomp-filter",
        str(verify(ROOT / "engines/tesseract/recognizer.bpf", FILTER_SHA)),
    ]
    for rights, path in (
        ("read-file,execute", binary),
        ("read-file,execute", Path("/lib64/ld-linux-x86-64.so.2")),
        ("read-file", Path("/usr/lib/x86_64-linux-gnu")),
        ("read-file", libs),
        ("read-file", verify(model.path, model.sha)),
        ("read-file", verify(TSV, TSV_SHA)),
    ):
        args.extend(("--landlock-rule", f"path-beneath:{rights}:{path}"))
    env = {
        "LD_LIBRARY_PATH": str(libs),
        "TESSDATA_PREFIX": "/opt/lang",
        "OMP_THREAD_LIMIT": "1",
        "MALLOC_ARENA_MAX": "2",
        "LC_ALL": "C",
        "PATH": "/usr/bin",
    }
    return [*args, str(binary), *cmd[1:]], env
