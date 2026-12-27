"""CLI entrypoint for the neutral /v1/review/* and /v1/control/* server."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

from adapters.host.review.control import ControlStore
from adapters.host.review.server import ThreadingUnixHTTPServer, create_review_server
from adapters.host.review.store import SnapshotArchiveReviewStore

ROOT = Path(__file__).resolve().parents[3]


def _listening_banner(server: object, *, host: str, unix_socket: Path | None) -> str:
    if isinstance(server, ThreadingUnixHTTPServer) or unix_socket is not None:
        return f"unidock Review & Control API listening on unix:{unix_socket}"
    port = getattr(server, "server_port", 0)
    return f"unidock Review Studio listening on http://{host}:{port}/"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshots", type=Path, default=ROOT / "corpus/snapshots")
    parser.add_argument("--unpacked", type=Path, default=ROOT / "corpus/unpacked")
    parser.add_argument("--index", type=Path, default=ROOT / "corpus/archive/index.json")
    parser.add_argument("--tools-config", type=Path, default=ROOT / "deploy/tools.example.json")
    parser.add_argument("--runtime-tools-config", type=Path, default=ROOT / "target/runtime/tools-active.json")
    parser.add_argument("--audit-report", type=Path, default=ROOT / "target/reports/corpus-synthesis-audit.json")
    parser.add_argument("--matrix-report", type=Path, default=ROOT / "target/reports/ocr-matrix.json")
    parser.add_argument("--learning-workspace", type=Path, default=ROOT / "target/learning/workspace")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--unix-socket", type=Path, default=None)
    parser.add_argument("--auth-token", default=None, help="Optional X-Unidock-Token (else UNIDOCK_REVIEW_TOKEN)")
    parser.add_argument("--check", action="store_true", help="Verify store loads cleanly and exit")
    args = parser.parse_args(argv)

    store = SnapshotArchiveReviewStore(args.snapshots, args.unpacked, index_path=args.index)
    control = ControlStore(
        store,
        template_tools_config=args.tools_config,
        runtime_tools_config=args.runtime_tools_config,
        audit_report_path=args.audit_report,
        matrix_report_path=args.matrix_report,
        learning_workspace=args.learning_workspace,
    )
    if args.check:
        listing = store.list_documents()
        print(f"Review store OK: total={listing['total']} approved={listing['approved']}")
        return 0
    server = create_review_server(
        store,
        control=control,
        host=args.host,
        port=args.port,
        unix_socket=args.unix_socket,
        auth_token=args.auth_token,
    )
    print(_listening_banner(server, host=args.host, unix_socket=args.unix_socket), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if args.unix_socket is not None and not args.unix_socket.is_symlink() and args.unix_socket.exists():
            args.unix_socket.unlink()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
