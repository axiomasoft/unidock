"""One disposable process for a single synthetic slot, including local-model doubles."""

import sys

from adapters.wire import encode, sha, strict


def read(packet):
    return [
        dict(
            estimate="001",
            address=f"A{i}",
            number=str(i),
            name="Материал",
            geometry=[i, 0, i + 1, 1],
            source=packet["source"],
            lexeme=value,
            value=value,
            unit="т",
            scale="1",
            basis=["header"],
            formula=None,
            state="present",
            confirmed=False,
        )
        for i, value in enumerate(packet["content"]["lines"])
    ]


def simulate(key, packet, route):
    rows = read(packet)
    mode = route["mode"]
    model = route["model"]
    n = packet["content"]["serial"]
    remote = mode in ("M3", "M4") and (mode == "M4" or n % 2 == 0)
    cli = remote and model in ("codex", "agy")
    metric = dict(
        cpu_ms=5 + int(mode != "M1") * 4,
        wall_ms=8 + n + int(remote) * 100,
        peak_mib=96 if model == "small" else 140,
        review_ms=0,
        calls=int(remote),
        launches=int(cli),
        usd8=100 * int(remote and not cli),
        unpriced=int(cli),
        frozen=0,
    )
    status = "ok"
    actual = model
    if remote and n in (10, 12, 14, 16):
        status = {10: "unknown", 12: "timeout", 14: "revoked", 16: "invalid"}[n]
        rows = None
        if n == 16:
            actual = "substitute"
        if n in (10, 12) and not cli:
            metric.update(frozen=500, usd8=0, unpriced=1)
    elif mode == "M1" and n % 6 == 1:
        status = "unsupported"
        rows = None
    elif rows and mode == "M2" and n % 10 == 1:
        rows.pop()
        status = "partial"
        metric["review_ms"] = 300
    elif n == 2 and model == "small":
        rows[0].update(address="C1", confirmed=True)
    elif rows and n % 11 == 3:
        rows[0]["lexeme"] += ".00"
    elif n == 7 and mode == "M4":
        rows[0]["value"], rows[1]["value"] = rows[1]["value"], rows[0]["value"]
        rows[0]["confirmed"] = True
    trace = dict(
        bundle=sha(packet),
        session=key,
        reported=actual,
        requested=model,
        task=sha([key, route]),
        usage=metric,
    )
    if status == "invalid":
        trace["reason"] = "unverified_identity"
    return dict(
        answer=rows,
        status=status,
        metrics=metric,
        identity=actual if actual == model else None,
        trace=trace,
    )


if __name__ == "__main__":
    sys.stdout.buffer.write(encode(simulate(**strict(sys.stdin.buffer.read()))))
