"""Copy this service's SQLite databases to <state dir>/snapshot/ (`make backup`).

Runs in the service's container. SQLite's online backup gives a consistent copy
while the service writes.
"""

import sqlite3

from nc_backup.config import state_dir

state = state_dir()
out = state / "snapshot"
out.mkdir(mode=0o700, exist_ok=True)
for db in sorted(state.glob("*.db")):
    if db.name == "fleet-cache.db":  # disposable: rebuilt from the backup servers
        continue
    src, dst = sqlite3.connect(db), sqlite3.connect(out / db.name)
    src.backup(dst)
    src.close()
    dst.close()
