"""Only dependency of the disposable CLI process is the Python standard library."""

import json
import os
import sys
import zlib
from pathlib import Path

assert not os.getenv("DBUS_SESSION_BUS_ADDRESS") and not Path("/run/user").exists()
assert not Path("/authority").exists() and not Path("/project").exists()
assert not Path("/in/secret").exists() and not os.access("/in", os.W_OK)
assert not Path("/out/result.json").exists()
codex = sys.argv[1] == "codex"
if codex:
    request = json.load(sys.stdin)
    assert "--image" in sys.argv and "--no-subagents" in sys.argv
else:
    request = json.loads(Path("/in/task.json").read_bytes())
    assert "--no-server" in sys.argv
raw = Path("/in/001.png").read_bytes()
value = str(zlib.decompress(raw[41:-16])[1])
answer = {k: value for k in request["targets"]}
text = json.dumps(answer)
if codex:
    Path("/out/result.json").write_text(text)
    for event in [
        {"type": "thread.started"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
        {"type": "turn.completed"},
    ]:
        print(json.dumps(event))
else:
    print(json.dumps({"status": "SUCCESS", "structured_output": answer}))
