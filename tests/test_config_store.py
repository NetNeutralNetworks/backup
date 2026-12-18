"""The configuration in the database, with the config file as its export."""

import json
import stat

import pytest
import yaml
from fastapi.testclient import TestClient

from nc_backup import config_store
from nc_backup.api import create_api_app
from nc_backup.config import AppConfig, load_api_config, state_dir
from nc_backup.store import JobStore


def _start(path):
    return config_store.at_start(
        path, lambda: load_api_config(path, initialize=True).backup_server
    )


def _stored():
    store = JobStore(state_dir() / "history.db")
    try:
        return store.config()
    finally:
        store.close()


def _write(path, port):
    path.write_text(
        yaml.safe_dump(
            {
                "tls": {"server_names": ["a.example"]},
                "backup_server": {"config": {"api": {"port": port}}},
            }
        )
    )


def test_the_file_is_stored_at_start_and_taken_again_when_edited(tmp_path):
    path = tmp_path / "config.yaml"
    _write(path, 9001)
    assert _start(path).config.api.port == 9001
    first = _stored()
    assert first["version"] == 1
    assert json.loads(first["doc"])["config"]["api"]["port"] == 9001

    assert _start(path).config.api.port == 9001  # unchanged: nothing is stored
    assert _stored()["version"] == 1

    _write(path, 9002)  # edited by hand
    assert _start(path).config.api.port == 9002
    assert _stored()["version"] == 2


def test_a_missing_file_is_written_from_the_database(tmp_path):
    path = tmp_path / "config.yaml"
    _write(path, 9001)
    _start(path)
    path.unlink()

    assert _start(path).config.api.port == 9001
    assert load_api_config(path).backup_server.config.api.port == 9001
    assert _stored()["version"] == 1


def test_a_change_is_stored_and_exported_together(tmp_path):
    path = tmp_path / "config.yaml"
    _write(path, 9001)
    client = TestClient(create_api_app(config=_start(path), config_path=path))

    body = client.get("/api/v1/config").json()
    body["api"]["port"] = 9002
    assert client.put("/api/v1/config", json=body).status_code == 200

    stored = _stored()
    assert stored["version"] == 2
    assert client.get("/api/v1/status").json()["config_version"] == 2
    on_file = yaml.safe_load(path.read_text())
    assert on_file["backup_server"] == json.loads(stored["doc"])
    assert on_file["tls"] == {"server_names": ["a.example"]}  # the file's own


def test_a_change_that_cannot_be_exported_is_not_stored(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    client = TestClient(create_api_app(config=AppConfig(), config_path=path))
    client.post("/api/v1/clusters", json={"name": "c1"})

    def full(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(config_store, "save_service_section", full)
    assert client.post("/api/v1/clusters", json={"name": "c2"}).status_code == 500

    names = [c["name"] for c in client.get("/api/v1/clusters").json()["clusters"]]
    assert names == ["c1"]
    stored = _stored()
    assert stored["version"] == 1
    assert [c["name"] for c in json.loads(stored["doc"])["clusters"]] == ["c1"]


def test_the_database_is_its_owners_alone(tmp_path):
    path = tmp_path / "history.db"
    path.touch(mode=0o644)
    store = JobStore(path)
    store.save_config("{}")
    for suffix in ("", "-wal", "-shm"):
        mode = stat.S_IMODE((tmp_path / f"history.db{suffix}").stat().st_mode)
        assert mode == 0o600
    store.close()


def test_a_stored_config_this_build_rejects_stops_the_start(tmp_path):
    path = tmp_path / "config.yaml"
    store = JobStore(state_dir() / "history.db")
    store.save_config(json.dumps({"no_such_key": 1}))
    store.close()

    with pytest.raises(ValueError):
        _start(path)
    assert json.loads(_stored()["doc"]) == {"no_such_key": 1}  # kept as it was
