"""Standalone isolated subprocess entry point for Level 2 math solver and RSS audit."""

from __future__ import annotations

import json
import sys

from adapters.ocr.verifier.models import MathGraph
from adapters.ocr.verifier.solver_worker import (
    current_peak_rss_kib,
    run_full_check_in_worker,
    solve_component,
)


def main() -> int:
    payload = json.loads(sys.stdin.read())
    if payload.get("mode") == "hc4_rss":
        print(json.dumps(run_full_check_in_worker(payload["graph"]), ensure_ascii=False))
        return 0
    graph = MathGraph.from_dict(payload["graph"])
    backend, mus_ids, diagnoses = solve_component(
        graph,
        payload["comp_factor_ids"],
        payload["comp_node_ids"],
        require_vipr=bool(payload.get("require_vipr", False)),
        random_seed=int(payload.get("random_seed", 42)),
    )
    out = {
        "solver_backend": backend,
        "mus_factors": list(mus_ids),
        "diagnoses": [d.to_dict() for d in diagnoses],
        "peak_rss_kib": current_peak_rss_kib(),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
