"""Run the client CLI as a module: `python -m nc_backup.cli ...`."""

from __future__ import annotations

from .client import main

if __name__ == "__main__":
    raise SystemExit(main())
