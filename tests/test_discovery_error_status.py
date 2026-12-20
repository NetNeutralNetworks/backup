"""Discovery failures map to HTTP status via app-level handlers (api.create_api_app).

Pins the mapping so a lost handler registration fails loudly.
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


_LOCATION = ("locate", f"/api/v1/vms/{_UUID}/location")
_POOLS = ("list_pools", "/api/v1/clusters/c1/hypervisors/hv1/pools")


@pytest.mark.parametrize(
    ("exc", "status", "asked"),
    [
        (discovery.DomainNotFound(_UUID), 404, _LOCATION),
        (discovery.DomainAmbiguous(_UUID, ["hv1", "hv2"]), 409, _LOCATION),
        (discovery.HostKeyUnverified("hv1 host key is not trusted"), 409, _LOCATION),
        (discovery.PoolNotFound("p"), 400, _POOLS),
        (discovery.PoolQueryError("cannot reach hv1"), 502, _POOLS),
    ],
)
def test_discovery_error_maps_to_status(tmp_path, monkeypatch, exc, status, asked):
    def _raise(*a, **k):
        raise exc

    function, path = asked
    monkeypatch.setattr(discovery, function, _raise)
    with TestClient(_app(tmp_path)) as client:
        resp = client.get(path)
    assert resp.status_code == status
    assert str(exc) in resp.json()["detail"]["message"]
