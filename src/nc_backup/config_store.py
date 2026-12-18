"""The configuration in the database, with the config file as its export.

`history.db` holds the config file's `backup_server` section. A change is
stored and written to the file in one step, so each can rebuild the other: at
start the file is taken when it differs from what is stored (edited by hand,
or a new database), and a file that is gone is written from the database.
`tls` is the server's own and lives in the file only.
"""

from __future__ import annotations

import functools
import json
import logging
import pathlib
import sqlite3
from collections.abc import Callable

from .config import AppConfig, save_service_section, state_dir
from .store import JobStore

logger = logging.getLogger(__name__)

_SECTION = "backup_server"


def at_start(path: pathlib.Path, load: Callable[[], AppConfig]) -> AppConfig:
    """The config a service starts with: `load()` reads the file, after a
    missing one is written from the database; what it reads is then stored.
    Without a usable database the file stands alone."""
    try:
        store = JobStore(state_dir() / "history.db")
    except (OSError, sqlite3.Error) as exc:
        logger.error("the configuration is not kept in the database: %s", exc)
        return load()
    try:
        row = store.config()
        if row is not None and not path.exists():
            save_service_section(path, _SECTION, json.loads(row["doc"]))
            logger.warning(
                "config file %s was gone: written from the database (version %d)",
                path,
                row["version"],
            )
        config = load()
        doc = config.model_dump(mode="json")
        if row is None or json.loads(row["doc"]) != doc:
            version = store.save_config(json.dumps(doc))
            logger.info("configuration version %d taken from %s", version, path)
        return config
    finally:
        store.close()


def save(path: pathlib.Path, config: AppConfig, store: JobStore | None) -> None:
    """Store a changed config and write it to the file: both, or neither."""
    doc = config.model_dump(mode="json")
    export = functools.partial(save_service_section, path, _SECTION, doc)
    if store is None:
        export()
    else:
        store.save_config(json.dumps(doc), export)
