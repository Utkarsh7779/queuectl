"""`python -m queuectl_web` -- run the dashboard server."""

from __future__ import annotations

import argparse
import os
import sys

from queuectl.store import default_data_dir

from .server import serve


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m queuectl_web",
        description="Serve the queuectl dashboard and its HTTP API.",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("QUEUECTL_WEB_HOST", "127.0.0.1"),
        help="bind address (default: 127.0.0.1; use 0.0.0.0 in Docker)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("QUEUECTL_WEB_PORT", "8787")),
        help="port (default: 8787)",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help=f"queue data directory (default: $QUEUECTL_HOME or {default_data_dir()})",
    )
    args = parser.parse_args(argv)
    serve(host=args.host, port=args.port, data_dir=args.data_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
