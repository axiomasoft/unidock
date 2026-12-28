#!/usr/bin/python3 -IB
"""Disposable CLI stand-in for synthetic arithmetic or an isolated synthetic OCR crop."""

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path


def transcribe(image):
    result = subprocess.run(  # noqa: S603
        ["/tesseract", str(image), "stdout", "-l", "rus", "--dpi", "300", "--psm", "7"],
        env={"LD_LIBRARY_PATH": "/libtess", "TESSDATA_PREFIX": "/lang", "OMP_THREAD_LIMIT": "1"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=1,
    )
    return result.stdout.decode().strip() or None


def main():
    route = Path(sys.argv[0]).name
    codex = route == "codex"
    fault = os.environ.get("TRIAL_FAULT")
    assert route in ("codex", "agy")
    assert not Path("/run").exists() and not list(Path("/home").iterdir())
    assert not os.access("/in", os.W_OK) and not list(Path("/out").iterdir())
    assert set(os.environ) <= {"TRIAL_FAULT", "HOME", "PATH", "LC_CTYPE", "PWD"}
    assert json.loads(Path("/in/schema.json").read_bytes())["required"] == ["t"]
    if codex:
        assert sys.argv[1] == "exec" and sys.argv[-1] == "-" and "--no-subagents" in sys.argv
        data = sys.stdin.buffer.read()
    else:
        assert "--no-server" in sys.argv and sys.argv[1] == "-p" and not sys.stdin.read()
        data = Path("/in/task.json").read_bytes()
    task = json.loads(data)
    assert set(task) == {"targets", "context", "text"}
    assert task["targets"] == ["t"]
    image = Path("/in/001.png")
    model = sys.argv[sys.argv.index("--model") + 1]
    revision = "1"
    if model == "tesseract-double":
        assert task["context"] == [] and "001.png" in task["text"]
        revision = hashlib.sha256(Path("/lang/rus.traineddata").read_bytes()).hexdigest()
        value = transcribe(image) if fault != "layer" else None
    else:
        assert model == "integer-double" and task["context"] == ["x", "y"]
        grid = json.loads(task["text"])
        assert set(grid) == {"operation", "x", "y"} and grid["operation"] in ("+", "*")
        x, y = int(grid["x"]), int(grid["y"])
        value = str(x * y if grid["operation"] == "*" else x + y)
    answer = {"other" if fault == "address" else "t": "99991" if fault == "wrong" else value}
    assert not codex or image.exists() == ("--image" in sys.argv)
    reads = [dict(tool="stdin" if codex else "read_file", sha=hashlib.sha256(data).hexdigest())]
    image_sha = None
    if image.exists() and fault != "layer":
        image_sha = hashlib.sha256(image.read_bytes()).hexdigest()
        reads.append(dict(tool="--image" if codex else "read_file", sha=image_sha))
    if fault == "range":
        reads[0]["sha"] = "elsewhere"
    trace = dict(
        reads=reads,
        image_sha=image_sha,
        physical=2 if fault == "retry" else 1,
        model="other" if fault == "model" else model,
        account="wrong" if fault == "identity" else "synthetic",
        revision="other" if fault == "revision" else revision,
    )
    Path("/out/trace.json").write_text(json.dumps(trace))
    if fault == "timeout":
        time.sleep(10)
    if fault == "large":
        print("x" * 65536)
    if codex:
        text = json.dumps(answer)
        result = Path("/out/result.json")
        if fault == "symlink":
            result.symlink_to("/in/schema.json")
        else:
            result.write_text(text)
        if fault == "early":
            print(json.dumps({"type": "item.completed", "item": {"type": "error"}}))
        for event in [
            {"type": "thread.started"},
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
            {"type": "turn.completed"},
        ]:
            print(json.dumps(event))
    else:
        response = json.dumps({} if fault == "discrepancy" else answer)
        print(json.dumps(dict(status="SUCCESS", structured_output=answer, response=response)))


if __name__ == "__main__":
    main()
