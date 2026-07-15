"""Package entrypoint for the server: `python -m nc_backup <serve-api|serve-ui> ...`.

The client CLI is a standalone tool — `nbctl` (or `python -m
nc_backup.cli`) — and is deliberately not dispatched from here, so the server
entrypoint never imports httpx/the client and vice versa.
"""

from __future__ import annotations

import argparse
import pathlib
import sys

from . import config as config_mod
from .log import configure_logging


def cmd_serve_api(args: argparse.Namespace) -> None:
    """Run the backup control-plane API service (HTTPS + mandatory mTLS)."""
    # Imported lazily so uvicorn/fastapi aren't loaded for the `client` command.
    from .serve import serve_api

    serve_api(args.config_file, host=args.host, port=args.port, log_level=args.log_level)


def cmd_serve_ui(args: argparse.Namespace) -> None:
    """Run the management web UI (separate process from the backup API)."""
    from .serve import serve_management

    serve_management(
        args.config_file, host=args.host, port=args.port, log_level=args.log_level
    )


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv

    parser = argparse.ArgumentParser(
        prog="nc-backup", description="nc-backup control-plane service."
    )
    subparsers = parser.add_subparsers(dest="command")

    parser_serve = subparsers.add_parser(
        "serve-api", help="Run the backup control-plane API service."
    )
    parser_serve.add_argument(
        "--config-file",
        type=pathlib.Path,
        default=config_mod.DEFAULT_CONFIG_PATH,
        help="Configuration file path",
    )
    parser_serve.add_argument("--host", help="Override the HTTPS bind address.")
    parser_serve.add_argument("--port", type=int, help="Override the HTTPS port.")
    parser_serve.add_argument(
        "--log-level",
        default="info",
        choices=["critical", "error", "warning", "info", "debug"],
        help="Log level (default: info).",
    )
    parser_serve.set_defaults(func=cmd_serve_api)

    parser_ui = subparsers.add_parser(
        "serve-ui", help="Run the management web UI service."
    )
    parser_ui.add_argument(
        "--config-file",
        type=pathlib.Path,
        default=config_mod.DEFAULT_CONFIG_PATH,
        help="Configuration file path",
    )
    parser_ui.add_argument("--host", help="Override the UI bind address.")
    parser_ui.add_argument("--port", type=int, help="Override the UI port.")
    parser_ui.add_argument(
        "--log-level",
        default="info",
        choices=["critical", "error", "warning", "info", "debug"],
        help="Log level (default: info).",
    )
    parser_ui.set_defaults(func=cmd_serve_ui)

    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    # Logging is configured once, here at the entrypoint; every module logs
    # through `logging.getLogger(__name__)` and inherits this setup.
    configure_logging(args.log_level.upper())
    args.func(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
