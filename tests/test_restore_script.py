"""deploy/restore.sh (`make restore`) checks an archive before it changes anything."""

import os
import sqlite3
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

REPO = Path(__file__).parent.parent
SCRIPT = REPO / "deploy" / "restore.sh"
API_FILES = (
    "tls/server.pem",
    "tls/server.key",
    "tls/cacert.pem",
    "api/config.yaml",
    "api/pki/cacert.pem",
    *(
        f"api/pki/{n}.{ext}"
        for n in ("admin", "gateway", "nc-backup-metrics")
        for ext in ("pem", "key")
    ),
    "state-api/snapshot/history.db",
)


def _without(name: str) -> list[str]:
    return [f for f in API_FILES if f != name]


def _archive(tmp_path: Path, files, link: str | None = None) -> Path:
    src = tmp_path / "src"
    for f in files:
        (src / f).parent.mkdir(parents=True, exist_ok=True)
        (src / f).write_text("backup")
    if link:
        (src / link).symlink_to("/etc/shadow")
    out = tmp_path / "backup.tar.gz"
    with tarfile.open(out, "w:gz") as tar:
        for top in sorted({f.split("/")[0] for f in files}):
            tar.add(src / top, arcname=top)
    return out


def _restore(tmp_path: Path, archive: Path, role: str = "api"):
    volumes = tmp_path / "volumes"
    (volumes / "api").mkdir(parents=True, exist_ok=True)
    (volumes / "api" / "config.yaml").write_text("current")
    env = {
        **os.environ,
        "VOLUMES": str(volumes),
        "ARCHIVE": str(archive),
        "ROLE": role,
        "COMPOSE": "true",
        "MAIN_SERVICE": "nc-backup-api",
        "REF": "",
    }
    run = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True)
    return run.returncode, (volumes / "api" / "config.yaml").read_text()


def test_restores_a_complete_archive(tmp_path):
    volumes = tmp_path / "volumes"
    # Snapshots a failed `make backup` left behind, and a live gateway database.
    for f, text in (
        ("state-api/snapshot/stale.db", "stale"),
        ("state-gateway/snapshot/gateway.db", "stale"),
        ("state-gateway/gateway.db", "live"),
    ):
        (volumes / f).parent.mkdir(parents=True, exist_ok=True)
        (volumes / f).write_text(text)
    rc, config = _restore(tmp_path, _archive(tmp_path, API_FILES))
    assert (rc, config) == (0, "backup")
    assert sorted(p.name for p in (volumes / "state-api").iterdir()) == ["history.db"]
    assert (volumes / "state-api" / "history.db").read_text() == "backup"
    assert sorted(p.name for p in (volumes / "state-gateway").iterdir()) == [
        "gateway.db"
    ]
    assert (volumes / "state-gateway" / "gateway.db").read_text() == "live"


@pytest.mark.parametrize(
    ("files", "link", "role"),
    [
        (["api/x"], None, "api"),  # no configuration
        (_without("state-api/snapshot/history.db"), None, "api"),
        (_without("api/pki/admin.key"), None, "api"),
        (API_FILES, None, "gateway"),  # another role's backup
        (API_FILES, "api/evil", "api"),  # a link
        ([*API_FILES, "other/x"], None, "api"),  # outside the backed-up trees
        ([*API_FILES, "state-api/history.db"], None, "api"),  # not a snapshot
        ([*API_FILES, "state-api/snapshot/x/y.db"], None, "api"),
    ],
)
def test_rejects_before_changing_anything(tmp_path, files, link, role):
    rc, config = _restore(tmp_path, _archive(tmp_path, files, link), role)
    assert (rc, config) == (1, "current")
    assert not list((tmp_path / "volumes").glob("pre-restore-*"))


def test_leaves_another_roles_trees_alone(tmp_path):
    # Older archives from an API host hold the gateway bundle `pki init` stages.
    files = [*API_FILES, "gateway/mtls/gateway.pem"]
    rc, config = _restore(tmp_path, _archive(tmp_path, files))
    assert (rc, config) == (0, "backup")
    assert not (tmp_path / "volumes" / "gateway").exists()


# `make backup` then `make restore`, as root with Docker: both stubbed.
_FAKE_COMPOSE = """#!/bin/sh
case "$1" in run) ;; *) exit 0 ;; esac
case "$*" in *nc-backup-api*) d=state-api ;; *) d=state-gateway ;; esac
export NC_BACKUP_STATE_DIR="$VOLS/$d"
exec "$PY" -
"""


@pytest.mark.parametrize("role", ["api", "gateway", "all"])
def test_make_backup_restores_on_the_same_role(tmp_path, role):
    vols = tmp_path / "volumes"
    for d in ("tls", "api", "gateway", "state-api", "state-gateway", "backups"):
        (vols / d).mkdir(parents=True)  # as `make install` lays them out
    files = ["tls/server.pem", "tls/server.key", "tls/cacert.pem"]
    dbs = []
    if role in ("api", "all"):
        files += [f for f in API_FILES if f.startswith("api/")]
        files.append("gateway/mtls/gateway.pem")  # staged by `pki init`
        dbs.append("state-api/history.db")
    if role in ("gateway", "all"):
        files.append("gateway/config.yaml")
        dbs.append("state-gateway/gateway.db")
    for f in files:
        (vols / f).parent.mkdir(parents=True, exist_ok=True)
        (vols / f).write_text("backup")
    for db in dbs:
        with sqlite3.connect(vols / db) as conn:
            conn.execute("CREATE TABLE t (v TEXT)")
            conn.execute("INSERT INTO t VALUES ('backup')")
        conn.close()
    compose = tmp_path / "compose"
    compose.write_text(_FAKE_COMPOSE)
    compose.chmod(0o755)
    stubs = tmp_path / "stubs.mk"
    stubs.write_text("_root:\n\t@:\n_idle:\n\t@:\n")
    env = {**os.environ, "VOLS": str(vols), "PY": sys.executable}

    def make(*args: str) -> None:
        cmd = ["make", "-s", "-f", "Makefile", "-f", str(stubs), *args]
        cmd += [f"ROLE={role}", f"VOLUMES={vols}", f"COMPOSE={compose}"]
        cmd.append(f"ENV_FILE={tmp_path / 'env' / '.env'}")
        run = subprocess.run(cmd, cwd=REPO, env=env, capture_output=True, text=True)
        assert run.returncode == 0, run.stderr

    make("backup")
    (archive,) = (vols / "backups").iterdir()
    for f in files:
        (vols / f).write_text("changed")
    for db in dbs:
        (vols / db).unlink()
    make("restore", f"FILE={archive.name}", "CONFIRM=yes")
    for f in files:
        # An API host leaves the gateway's tree out, and so alone.
        kept = role == "api" and f.startswith("gateway/")
        assert (vols / f).read_text() == ("changed" if kept else "backup"), f
    for db in dbs:
        with sqlite3.connect(vols / db) as conn:
            assert conn.execute("SELECT v FROM t").fetchall() == [("backup",)]
        conn.close()
