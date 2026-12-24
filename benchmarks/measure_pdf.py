"""Measure one E05 page at a time, including both independent paths, without PG."""

import json
import os
import resource
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from benchmarks import corpus

sys.path.insert(0, str(corpus.ROOT / "experiments/pdf"))
import worker
from layers import observe, recognize


def cpu(who):
    usage = resource.getrusage(who)
    return usage.ru_utime + usage.ru_stime


def tree_rss(pid):
    # Linux RSS sum, including shared pages in each process. Sampled, not cgroup memory.
    root = Path("/proc") / str(pid)
    try:
        children = (root / f"task/{pid}/children").read_text().split()
        rss = (
            int((root / "statm").read_text().split()[1])
            * os.sysconf("SC_PAGE_SIZE")
            // 1024
        )
    except (OSError, IndexError):
        return 0
    return rss + sum(tree_rss(child) for child in children)


def measure(name, action):
    done = threading.Event()
    samples = []

    def monitor():
        while not done.is_set():
            samples.append(tree_rss(os.getpid()))
            done.wait(0.02)

    def usage():
        return cpu(resource.RUSAGE_SELF)

    monitor_thread = threading.Thread(target=monitor)
    monitor_thread.start()
    start = time.monotonic()
    initial = usage()
    offset = len(worker.STATS)
    try:
        details = action()
    finally:
        done.set()
        monitor_thread.join()
    elapsed = time.monotonic() - start
    calls = worker.STATS[offset:]
    seconds = usage() - initial + sum(c["cpu_s"] for c in calls)
    return {
        "case": name,
        "wall_s": round(elapsed, 3),
        "cpu_s": round(seconds, 3),
        "cores": round(seconds / elapsed, 2),
        "sampled_tree_kib": max(samples),
        "worker_peak_kib": max(c["rss_kib"] for c in calls),
        "details": details,
        "processes": calls,
    }


def page(path, n, dpi):
    m, a, b = observe(path, n, dpi)
    o = recognize(m, a, b)
    worker.require(
        not {"paddle_failed", "tesseract_failed"}.intersection(o["gaps"]), "ocr failure"
    )
    return {
        "page": n,
        "dpi": dpi,
        "size": m["size"],
        "glyphs": len(m["native"]["glyphs"]),
        "paddle_words": len(o["paddle"]),
        "tesseract_words": len(o["tesseract"]),
        "review": o["gaps"],
    }


def track_workers():
    # The outer RUSAGE_CHILDREN only sees the sandbox launcher here.
    # Measure inside the namespace with the same GNU time as the RSS check.
    process_cpu = []

    def measured_run(cmd, *, check, **kwargs):
        cmd = list(cmd)
        cmd[cmd.index("rss=%M")] = "worker_cpu=%U %S rss=%M"
        result = subprocess.run(cmd, check=check, **kwargs)
        stream = kwargs["stderr"]
        stream.seek(max(0, stream.tell() - 2048))
        tail = stream.read().rsplit(b"worker_cpu=", 1)[-1].split()
        process_cpu.append(round(float(tail[0]) + float(tail[1]), 2))
        return result

    saved = worker.run

    def timed(*args, **kwargs):
        result = saved(*args, **kwargs)
        worker.STATS[-1]["cpu_s"] = process_cpu[-1]
        return result

    worker.subprocess = SimpleNamespace(run=measured_run)
    worker.run = timed


def main():
    inputs = corpus.prepare()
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
    report["cases"] = [
        measure("ready", worker.probe),
        measure("mixed", lambda: page(worker.WORK / "mixed.pdf", 5, 300)),
        measure(
            "EST-PDF-COM-001",
            lambda: page(inputs / "estimates/EST-PDF-COM-001.pdf", 1, 144),
        ),
        measure(
            "NEG-PDF-JOURNAL-001",
            lambda: page(inputs / "estimates/NEG-PDF-JOURNAL-001.pdf", 2, 144),
        ),
    ]
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
