"""Measure one OCR page at a time, including both independent paths, without PG."""

import argparse
import json
import os
import resource
import subprocess
import threading
import time
from decimal import Decimal
from pathlib import Path
from types import ModuleType

from adapters.ocr.engines import worker
from adapters.ocr.service.page_prep import read as read_page
from benchmarks import corpus
from engines.tesseract import probe
from ops.scratch import Scratch


def cpu(who):
    usage = resource.getrusage(who)
    return usage.ru_utime + usage.ru_stime


def tree_rss(pid):
    # Linux RSS sum, including shared pages in each process. Sampled, not cgroup memory.
    root = Path("/proc") / str(pid)
    try:
        children = (root / f"task/{pid}/children").read_text().split()
        rss = int((root / "statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE") // 1024
    except (OSError, IndexError):
        return 0
    return rss + sum(tree_rss(child) for child in children)


def measure(name, action):
    done = threading.Event()
    peak_kib = tree_rss(os.getpid())

    def monitor():
        nonlocal peak_kib
        while not done.wait(0.02):
            peak_kib = max(peak_kib, tree_rss(os.getpid()))

    def usage():
        return cpu(resource.RUSAGE_SELF)

    monitor_thread = threading.Thread(target=monitor)
    monitor_thread.start()
    start = time.monotonic()
    initial = usage()
    try:
        with worker.capture_stats() as calls:
            details = action()
    finally:
        done.set()
        monitor_thread.join()
    elapsed = time.monotonic() - start
    corpus.check(bool(calls), "no recorded worker calls")
    seconds = usage() - initial + sum(c["cpu_s"] for c in calls)
    return {
        "case": name,
        "wall_s": round(elapsed, 3),
        "cpu_s": round(seconds, 3),
        "cores": round(seconds / elapsed, 2),
        "sampled_tree_kib": peak_kib,
        "worker_peak_kib": max(c["rss_kib"] for c in calls),
        "details": details,
        "processes": calls,
    }


def _ready() -> dict:
    """Check the selected models and recognize the same synthetic PDF as the CPU image."""
    worker.ACTIVE.check()
    with Scratch() as tmp:
        source = Path(tmp) / "probe.pdf"
        source.write_bytes(probe.page())
        image = worker.rasterize(source, 1, 300)
        words = worker.tesseract(image, 300)
    corpus.check([word["text"] for word in words] == [probe.EXPECTED, probe.EXPECTED], "recognition")
    return {"words": len(words), "profile": worker.ACTIVE.name}


def page(path, n, dpi):
    result = read_page(path, n, "prepared")
    return {
        "page": n,
        "dpi": dpi,
        "size": [0, 0],
        "glyphs": len(result["native"]["glyphs"]),
        "paddle_words": 0,
        "tesseract_words": len(result["words"]),
        "review": [],
    }


def track_workers():
    # The outer RUSAGE_CHILDREN only sees the sandbox launcher here.
    # Measure inside the namespace with the same GNU time as the RSS check.
    current = threading.local()
    record = worker._record_stat
    time_format = "worker_cpu=%U %S rss=%M"

    def measured_run(cmd, *, check, **kwargs):
        cmd = list(cmd)
        if "rss=%M" in cmd:
            cmd[cmd.index("rss=%M")] = time_format
        else:
            # pdf-render-worker uses capture_output and has no inner GNU time.
            cmd = ["/usr/bin/time", "-f", time_format, "--", *cmd]
        result = subprocess.run(cmd, check=check, **kwargs)  # noqa: S603
        if "stderr" in kwargs:
            stream = kwargs["stderr"]
            stream.seek(max(0, stream.tell() - 2048))
            output = stream.read()
        else:
            output = result.stderr
        _, marker, tail = output.rpartition(b"worker_cpu=")
        corpus.check(marker and len(tail.split()) == 3, "missing worker timing")
        user, system, rss = tail.split()
        current.cpu_s = float(Decimal(user.decode("ascii")) + Decimal(system.decode("ascii")))
        current.peak_kib = int(rss.removeprefix(b"rss="))
        return result

    def measured_stat(entry):
        # Record before routing to capture_stats() or the bounded global history.
        record(dict(entry, cpu_s=current.cpu_s, rss_kib=current.peak_kib))

    class _TimedSubprocess(ModuleType):
        # Keep instrumentation local to the worker module.
        run = staticmethod(measured_run)

    worker.subprocess = _TimedSubprocess("subprocess")
    worker._record_stat = measured_stat


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--case",
        action="append",
        default=[],
        help="Case specification as path:page:dpi (repeatable); defaults to ready + discovered PDFs",
    )
    args = parser.parse_args()
    track_workers()
    report = {
        "affinity": sorted(os.sched_getaffinity(0)),
        "binary": worker.BINARY,
        "tesseract": worker.ACTIVE.manifest(),
        "model": next(
            line.split(":", 1)[1].strip()
            for line in Path("/proc/cpuinfo").read_text().splitlines()
            if line.startswith("model name")
        ),
    }
    cases = [measure("ready", _ready)]
    if args.case:
        for spec in args.case:
            raw_path, page_str, dpi_str = spec.rsplit(":", 2)
            p = Path(raw_path)
            cases.append(measure(p.stem, lambda p=p, n=int(page_str), d=int(dpi_str): page(p, n, d)))
    else:
        inputs = corpus.prepare()
        for pdf in sorted(inputs.rglob("*.pdf"))[:2]:
            cases.append(measure(pdf.stem, lambda p=pdf: page(p, 1, 144)))
    report["cases"] = cases
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
