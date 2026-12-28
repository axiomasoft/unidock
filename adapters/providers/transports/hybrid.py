"""Experimental, grid-only handoff from technical/2 to the E08 simulator."""

import re
from dataclasses import dataclass

from ..protocol import Packet, encode, require, sha

RULES = "grid-review/1"
VISIBLE = {"sheet": "visible", "row": False, "col": False}
BINARY = re.compile(r"([A-Z]{1,3}[1-9][0-9]{0,6})([+*])([A-Z]{1,3}[1-9][0-9]{0,6})")
INTEGER = re.compile(r"-?(?:0|[1-9][0-9]{0,7})")


@dataclass(frozen=True)
class Decision:
    evidence: dict
    cause: str
    local: str | None = None
    packet: Packet | None = None

    @property
    def key(self):
        # Independent of the selected channel, balance and reply.
        return sha([RULES, self.evidence["job"], self.evidence["target"]])

    def record(self):
        return dict(
            key=self.key,
            rules=RULES,
            cause=self.cause,
            evidence=self.evidence,
            local=self.local,
            packet_sha=sha(self.packet.instruction()) if self.packet else None,
        )


def numeric(value):
    cell = value["cell"]
    return cell["type"] == "n" and value["state"] == "present" and INTEGER.fullmatch(value["lexeme"] or "") is not None


def classify(window, method):
    """Use only the sealed observations and outcomes restored by library outcome."""
    (outcome,) = window["outcomes"]
    item = outcome["item"]
    observations = window["observations"]
    target = observations[item]
    address = target["address"]
    evidence = dict(job=window["job"], target=item, observations=observations, outcome=outcome, method=method)
    context = {}
    for name, observation in observations.items():
        a, v = observation["address"], observation["value"]
        require(
            v["layer"] == "grid"
            and a["selector"] == {"cell": v["cell"]["cell"]}
            and all(a[k] == address[k] for k in ("space", "rev", "snap", "part"))
            and v["state"] == v["cell"]["cache"]["state"],
            "binding",
        )
        if v["cell"]["visibility"] != VISIBLE:
            return Decision(evidence, "hidden")
        if v["cell"]["merge_origin"] or v["cell"]["master_cell"]:
            return Decision(evidence, "dependent_cell")
        if name != item:
            context[a["selector"]["cell"]] = v
    value = target["value"]
    formula = value["cell"]["formula"]
    if outcome["verification"] not in (None, "unresolved"):
        return Decision(evidence, "reviewed_or_disputed")
    if target["profile"] != "decimal":
        return Decision(evidence, outcome["reason"] or "unsupported_profile")
    candidate = (outcome["proposal"] or {}).get("decimal")
    if not formula:
        if candidate is not None and value["cell"]["type"] == "n":
            return Decision(evidence, "literal", candidate)
        return Decision(evidence, outcome["reason"] or "not_numeric")
    match = BINARY.fullmatch(formula["source"])
    if not match or formula["attributes"] or value["cell"]["type"] != "n":
        return Decision(evidence, "unsupported_formula")
    left, op, right = match.groups()
    if left == right or set(context) != {left, right} or len(observations) != 3:
        return Decision(evidence, "context_mismatch")
    operands = [context[left], context[right]]
    if not all(numeric(v) and v["cell"]["formula"] is None for v in operands):
        return Decision(evidence, "operand_unavailable")
    x, y = [v["lexeme"] for v in operands]
    if value["state"] == "absent":
        cause = "cache_absent"
    elif numeric(value) and candidate is not None:
        calculated = int(x) + int(y) if op == "+" else int(x) * int(y)
        if int(value["lexeme"]) == calculated:
            return Decision(evidence, "cache_consistent", candidate)
        cause = "cache_conflict"
    else:
        return Decision(evidence, "cache_" + value["state"])
    # Do not forward the stale candidate, cell names, addresses or surrounding row.
    text = encode(dict(operation=op, x=x, y=y)).decode()
    return Decision(evidence, cause, packet=Packet(("t",), ("x", "y"), text))


def decisions(run):
    method = run["scope"]["method"]
    handler = method["handler"]
    require(
        handler["family"] == "technical" and handler["version"] == "2" and handler["schema"] == "local-answer/1",
        "method",
    )
    rows = [classify(w, method) for w in run["windows"]]
    require(
        len({sha(d.evidence["observations"][d.evidence["target"]]["address"]) for d in rows}) == len(rows),
        "duplicate target",
    )
    return rows
