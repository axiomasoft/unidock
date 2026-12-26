"""CLI entrypoint for the local Side-by-Side Review Studio."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

from adapters.host.review.server import create_review_server
from adapters.host.review.store import SnapshotArchiveReviewStore

ROOT = Path(__file__).resolve().parents[3]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshots", type=Path, default=ROOT / "corpus/snapshots")
    parser.add_argument("--unpacked", type=Path, default=ROOT / "corpus/unpacked")
    parser.add_argument("--index", type=Path, default=ROOT / "corpus/archive/index.json")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--check", action="store_true", help="Verify store loads cleanly and exit")
    args = parser.parse_args(argv)

    store = SnapshotArchiveReviewStore(args.snapshots, args.unpacked, index_path=args.index)
    if args.check:
        listing = store.list_documents()
        print(f"Review store OK: total={listing['total']} approved={listing['approved']}")
        return 0
    server = create_review_server(store, host=args.host, port=args.port)
    print(f"unidock Review Studio listening on http://{args.host}:{server.server_port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
