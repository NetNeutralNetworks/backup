"""Logging setup for the service.

Configured exactly once, by the entrypoint (`__main__.main`): a single package
logger (`nc_backup`) with a stderr handler, isolated from the root logger
(`propagate = False`) so it coexists cleanly with uvicorn's own logging
config. Every module gets its own child logger with
`logger = logging.getLogger(__name__)` at module top — no module configures
handlers, formats or levels itself. The CLI client keeps printing to stderr
since it's a user-facing terminal tool, not the service.
"""

from __future__ import annotations

import logging
import sys

PACKAGE_LOGGER = "nc_backup"

_configured = False


def configure_logging(level: int | str = "INFO") -> logging.Logger:
    """Configure the package logger once; safe to call repeatedly."""
    global _configured
    logger = logging.getLogger(PACKAGE_LOGGER)
    logger.setLevel(level)
    if not _configured:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)-8s %(name)s: %(message)s",
                datefmt="%Y-%m-%dT%H:%M:%S%z",
            )
        )
        logger.addHandler(handler)
        logger.propagate = False
        _configured = True
    return logger
