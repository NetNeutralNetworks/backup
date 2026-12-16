"""Discovery failures map to HTTP status via app-level handlers (api.create_api_app).

The per-route try/except ladders these replaced were duplicated across five
routes; this pins the mapping so a lost handler registration fails loudly.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from nc_backup.api import create_api_app
from nc_backup.config import AppConfig
from nc_backup.hypervisor import discovery

_UUID = "a1a1a1a1-1111-1111-1111-111111111111"


def _app(tmp_path):
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [{"uuid": _UUID}],
            }
        ],
    )
    return create_api_app(config=cfg, config_path=tmp_path / "config.yaml")


@pytest.mark.parametrize(
    ("exc", "status"),
    [
        (discovery.DomainNotFound(_UUID), 404),
        (discovery.DomainAmbiguous(_UUID, ["hv1", "hv2"]), 409),
        (discovery.HostKeyUnverified("hv1 host key is not trusted"), 409),
        (discovery.PoolQueryError("cannot reach hv1"), 502),
    ],
)
def test_discovery_error_maps_to_status(tmp_path, monkeypatch, exc, status):
    def _raise(*a, **k):
        raise exc

    monkeypatch.setattr(discovery, "locate", _raise)
    with TestClient(_app(tmp_path)) as client:
        resp = client.get(f"/api/v1/vms/{_UUID}/location")
    assert resp.status_code == status
    assert str(exc) in resp.json()["detail"]
