#!/usr/bin/env python
"""Regenerate docs/openapi.api.yaml from the FastAPI app.

All spec metadata (info, servers, security schemes) is declared in
nc_backup.api; this script only dumps the schema from a throwaway app
instance, sorts the paths, and writes YAML. The gateway spec
(docs/openapi.gateway.yaml) is hand-written and not touched here.
"""

from __future__ import annotations

import os
import pathlib
import tempfile

import yaml

from nc_backup.api import create_api_app
from nc_backup.config import AppConfig

DOCS = pathlib.Path(__file__).resolve().parent.parent / "docs"

# Fixed top-level key order keeps regeneration diffs minimal.
KEY_ORDER = ("openapi", "info", "paths", "components", "servers", "security")


def _app():
    tmp = pathlib.Path(tempfile.mkdtemp())
    os.environ["NC_BACKUP_STATE_DIR"] = str(tmp)  # keep the throwaway app off /var
    cfg = AppConfig(
        repositories={"repositories": [{"name": "default", "dir": str(tmp / "b")}]},
        clusters=[
            {"name": "c1", "hypervisors": [{"name": "hv1", "fqdn": "h"}], "vms": []}
        ],
    )
    return create_api_app(config=cfg, config_path=tmp / "config.yaml")


def main() -> None:
    schema = _app().openapi()
    schema["paths"] = dict(sorted(schema["paths"].items()))
    out = {k: schema[k] for k in KEY_ORDER}
    out.update({k: v for k, v in schema.items() if k not in KEY_ORDER})
    dst = DOCS / "openapi.api.yaml"
    with dst.open("w") as f:
        yaml.safe_dump(
            out,
            f,
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
            width=100,
        )
    print(f"wrote {dst} ({len(out['paths'])} paths)")


if __name__ == "__main__":
    main()
