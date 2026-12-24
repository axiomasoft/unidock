"""E13: two synthetic output envelopes. Optional CLI calls limited to version and help."""
import argparse
import json
import subprocess

FLAGS = {
    "codex": ["--output-schema", "--output-last-message", "--json", "--image", "--ephemeral",
              "--sandbox", "--no-read-memories", "--web-search", "--no-subagents"],
    "agy": ["--print", "--output-format", "--json-schema", "--print-timeout",
            "--disable-slash-commands", "--sandbox", "--no-server"],
}


def probe():
    for binary, flags in FLAGS.items():
        def read(*args):
            return subprocess.check_output([binary, *args], text=True, stdin=subprocess.DEVNULL,
                                           stderr=subprocess.STDOUT, timeout=10)
        version = read("--version").strip()
        help_text = read("exec", "--help") if binary == "codex" else read("--help")
        missing = [flag for flag in flags if flag not in help_text]
        if missing:
            raise RuntimeError(f"{binary} missing flags {missing}")
        print(binary, version, "help flags present:", len(flags))


def no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def decide(channel, packet, *, still_allowed=True, uncertain=False):
    # Caller retains its attempt record even for rejected output. No automatic resend.
    if uncertain:
        return "reconcile"
    if not still_allowed:
        return "denied"
    if len(packet) > 8192:
        return "limit"
    try:
        body = json.loads(packet, object_pairs_hook=no_duplicates)
    except ValueError:
        return "invalid"
    if not isinstance(body, dict):
        return "invalid"
    if channel == "agy":
        if body.get("status") != "SUCCESS" or body.get("finished_reason") == "print_timeout":
            return "reconcile"
        body = body.get("structured_output")
    elif channel != "codex":
        return "unsupported"
    if not isinstance(body, dict) or set(body) != {"task", "items", "gaps"}:
        return "invalid"
    if body["task"] != "sample-1" or not isinstance(body["items"], list) or not isinstance(body["gaps"], list):
        return "invalid"
    # Two synthetic targets. Context addresses must never count as a third target.
    originals = {"s1#sheet1!F3": "600", "s1#sheet1!E3": "1.250"}
    seen = set()
    for gap, entries in [(False, body["items"]), (True, body["gaps"])]:
        field = "reason" if gap else "lexeme"
        for item in entries:
            if not isinstance(item, dict) or set(item) != {"address", field}:
                return "invalid"
            address, value = item["address"], item[field]
            if not isinstance(address, str) or address not in originals or address in seen:
                return "bad_address"
            if not isinstance(value, str) or not value.strip():
                return "invalid"
            if not gap and originals[address] != value:
                return "disputed"
            seen.add(address)
    if seen != originals.keys():
        return "silent_gap"
    return "partial" if body["gaps"] else "anchored"


def synthetic():
    a = {"address": "s1#sheet1!F3", "lexeme": "600"}
    b = {"address": "s1#sheet1!E3", "lexeme": "1.250"}
    task = {"task": "sample-1", "items": [a, b], "gaps": []}
    cases = [
        (task, {}, "anchored"),
        (task, {"still_allowed": False}, "denied"),
        (task, {"uncertain": True}, "reconcile"),
        (dict(task, task="other"), {}, "invalid"),
        (dict(task, items=[a]), {}, "silent_gap"),
        (dict(task, items=[a, a]), {}, "bad_address"),
        (dict(task, items=[a, dict(b, address="s2#sheet1!E3")]), {}, "bad_address"),
        (dict(task, items=[a, dict(b, lexeme="1.25")]), {}, "disputed"),
        (dict(task, items=[a], gaps=[{"address": b["address"], "reason": "unreadable"}]), {}, "partial"),
    ]
    total = 0
    for channel in FLAGS:
        for response, options, expected in cases:
            envelope = response if channel == "codex" else {"status":"SUCCESS", "structured_output":response}
            actual = decide(channel, json.dumps(envelope), **options)
            if actual != expected:
                raise AssertionError((channel, expected, actual))
            total += 1
        for packet, expected in [("{", "invalid"), ('{"a":1,"a":2}', "invalid"), (" " * 8193, "limit")]:
            if decide(channel, packet) != expected:
                raise AssertionError((channel, expected))
            total += 1
    for payload, expected in [({"status":"SUCCESS", "response":"{}"}, "invalid"),
                              ({"status":"SUCCESS", "finished_reason":"print_timeout"}, "reconcile")]:
        if decide("agy", json.dumps(payload)) != expected:
            raise AssertionError(expected)
        total += 1
    print("synthetic transport checks:", total, "model calls: 0")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--probe", action="store_true", help="also read installed CLI version and help")
    if parser.parse_args().probe:
        probe()
    synthetic()
