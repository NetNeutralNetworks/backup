"""Package entrypoint: `python -m nc_backup <serve|client> ...`.

The legacy cron CLI stays in the repo-root `main.py`; the new service and its
API client live here in the package.
"""

from __future__ import annotations

import argparse
import pathlib
import sys

from . import config as config_mod


def cmd_serve(args: argparse.Namespace) -> None:
    """Run the control-plane API service (walking skeleton: plain HTTP)."""
    # Imported lazily so `serve` (and uvicorn) isn't loaded for other commands.
    from .serve import serve

    serve(
        args.config_file,
        host=args.host,
        port=args.port,
        log_level=args.log_level,
    )


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv

    # `client` passes all of its own arguments through to the API client CLI.
    # Dispatch it before argparse so client flags (`--url`/`-v`/`--raw`) aren't
    # (mis)interpreted here. `python -m nc_backup -h` still lists `client`.
    if argv and argv[0] == "client":
        # Imported lazily so httpx isn't loaded for the `serve` command.
        from .client import main as client_main

        return client_main(argv[1:])

    parser = argparse.ArgumentParser(
        prog="nc-backup", description="nc-backup control-plane service and API client."
    )
    subparsers = parser.add_subparsers(dest="command")

    parser_serve = subparsers.add_parser(
        "serve", help="Run the control-plane API service."
    )
    parser_serve.add_argument(
        "--config-file",
        type=pathlib.Path,
        default=config_mod.DEFAULT_CONFIG_PATH,
        help="Configuration file path",
    )
    parser_serve.add_argument("--host", help="Override the API bind address.")
    parser_serve.add_argument("--port", type=int, help="Override the API port.")
    parser_serve.add_argument(
        "--log-level",
        default="info",
        choices=["critical", "error", "warning", "info", "debug", "trace"],
        help="Log level (default: info).",
    )
    parser_serve.set_defaults(func=cmd_serve)

    # Registered for `-h` visibility; actual dispatch is the short-circuit above.
    subparsers.add_parser(
        "client", help="Talk to the API (run 'client -h' for commands).", add_help=False
    )

    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    args.func(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
