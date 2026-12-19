"""deploy/restore.sh (`make restore`) checks an archive before it changes anything."""

import os
import subprocess
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "deploy" / "restore.sh"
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
        ([*API_FILES, "gateway/config.yaml"], None, "api"),  # not this role's
        ([*API_FILES, "state-api/history.db"], None, "api"),  # not a snapshot
        ([*API_FILES, "state-api/snapshot/x/y.db"], None, "api"),
    ],
)
def test_rejects_before_changing_anything(tmp_path, files, link, role):
    rc, config = _restore(tmp_path, _archive(tmp_path, files, link), role)
    assert (rc, config) == (1, "current")
    assert not list((tmp_path / "volumes").glob("pre-restore-*"))
