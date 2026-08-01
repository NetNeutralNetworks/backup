"""Package entrypoint for the server: `python -m nc_backup <serve-api|serve-gateway> ...`.

The client CLI is a standalone tool — `nbctl` (or `python -m
nc_backup.cli`) — and is deliberately not dispatched from here, so the server
entrypoint never imports httpx/the client and vice versa.
"""

from __future__ import annotations

import argparse
import logging
import pathlib
import sys

from . import config as config_mod


def configure_logging(level: int | str = "INFO") -> logging.Logger:
    """Configure the package logger once; safe to call repeatedly."""
    logger = logging.getLogger("nc_backup")
    logger.setLevel(level)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)-8s %(name)s: %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S%z",
        )
    )
    logger.addHandler(handler)
    logger.propagate = False
    return logger


def cmd_serve_api(args: argparse.Namespace) -> None:
    """Run the backup control-plane API service (HTTPS + mandatory mTLS)."""
    # Imported lazily so uvicorn/fastapi aren't loaded for the `client` command.
    from .serve import serve_api

    serve_api(
        args.config_file, host=args.host, port=args.port, log_level=args.log_level
    )


def cmd_serve_gateway(args: argparse.Namespace) -> None:
    """Run the gateway (separate process from the backup API)."""
    from .serve import serve_gateway

    serve_gateway(
        args.config_file, host=args.host, port=args.port, log_level=args.log_level
    )


def _add_serve_args(p: argparse.ArgumentParser, default_config: pathlib.Path) -> None:
    """Common bind/config/log options shared by both service subcommands."""
    p.add_argument(
        "--config-file",
        type=pathlib.Path,
        default=default_config,
        help=f"Configuration file path (default: {default_config})",
    )
    p.add_argument("--host", help="Override the server bind address.")
    p.add_argument("--port", type=int, help="Override the server port.")
    p.add_argument(
        "--log-level",
        default="info",
        choices=["critical", "error", "warning", "info", "debug"],
        help="Log level (default: info).",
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
    _add_serve_args(parser_serve, config_mod.DEFAULT_API_CONFIG_PATH)
    parser_serve.set_defaults(func=cmd_serve_api)

    parser_gateway = subparsers.add_parser(
        "serve-gateway", help="Run the gateway (web UI + API proxy)."
    )
    _add_serve_args(parser_gateway, config_mod.DEFAULT_GATEWAY_CONFIG_PATH)
    parser_gateway.set_defaults(func=cmd_serve_gateway)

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
