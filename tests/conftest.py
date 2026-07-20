"""Shared test fixtures/helpers.

- `certs`: one session-scoped throwaway PKI for every TLS test, generated
  in-process with nc_backup.ca itself (no openssl subprocess; one shared
  PKI per session keeps TLS tests uniform and cheap).
- `fake_locate`: canonical discovery stub — the VM lives on the first
  hypervisor and its domain name is its uuid. Import it from conftest instead
  of redefining it per test file.
"""

from __future__ import annotations

import pytest

from nc_backup import discovery, hostkeys
from nc_backup.cli.ca import generate_ca, issue_client_cert, issue_server_cert
from nc_backup.config import ADMIN_CN, METRICS_CN, UI_CN
from nc_backup.discovery import DomainLocation


def fake_locate(
    hypervisors,
    uuid,
    virsh_command="virsh",
    *,
    runner=None,
    record=None,
    timeout=None,
    ssh_dir=None,
    tls_dir=None,
):
    """discovery.locate stand-in: first hypervisor wins, name == uuid."""
    return DomainLocation(hypervisor=hypervisors[0], name=uuid, state="shut off")


@pytest.fixture(autouse=True)
def _isolated_state_dir(monkeypatch, tmp_path_factory):
    """Point the job/history DB at a per-test tmp dir.

    SystemConfig.state_dir defaults to /var/lib/nc-backup (read via
    NC_BACKUP_STATE_DIR); tests neither have that writable nor want a DB shared
    across tests, so each test gets its own isolated state dir.
    """
    monkeypatch.setenv("NC_BACKUP_STATE_DIR", str(tmp_path_factory.mktemp("state")))


@pytest.fixture(autouse=True)
def _no_real_disk_sizes(monkeypatch):
    """The free-space guard estimates a full/copy backup's size via
    `virsh domblkinfo`. Stub it so unit tests don't shell out to a real
    (absent) hypervisor; tests that exercise the guard set the volume usage
    and reservations explicitly instead.
    """
    monkeypatch.setattr(discovery, "disk_sizes", lambda *a, **k: {})


@pytest.fixture(autouse=True)
def _no_real_keyscan(monkeypatch):
    """Never spawn a real ssh-keyscan (hypervisor add/update auto-scans).

    Tests that exercise scanning pass their own `runner=`; everything else
    (e.g. hypervisor CRUD) gets a runner that fails fast, which `scan`
    reports as a per-host error instead of touching the network.
    """

    def guard(timeout):
        def run(argv):
            raise RuntimeError("ssh-keyscan disabled in tests")

        return run

    monkeypatch.setattr(hostkeys, "_make_runner", guard)


@pytest.fixture(scope="session")
def certs(tmp_path_factory) -> dict[str, str]:
    """Throwaway PKI: CA + server cert (localhost) + client + admin bundles.

    Same file-name keys the tests used with the old per-module openssl
    fixture: ca.crt/ca.key, server.crt/server.key, client.crt/client.key,
    admin.crt/admin.key.
    """
    d = tmp_path_factory.mktemp("certs")
    ca_cert, ca_key = generate_ca("nc-backup-test-CA", days=2)
    server_cert, server_key = issue_server_cert(
        ca_cert.encode(), ca_key.encode(), "localhost", sans=["localhost", "127.0.0.1"]
    )
    client_cert, client_key = issue_client_cert(
        ca_cert.encode(), ca_key.encode(), "dashboard.ncubed.internal", days=2
    )
    admin_cert, admin_key = issue_client_cert(
        ca_cert.encode(), ca_key.encode(), ADMIN_CN, days=2
    )
    ui_cert, ui_key = issue_client_cert(
        ca_cert.encode(), ca_key.encode(), UI_CN, days=2
    )
    metrics_cert, metrics_key = issue_client_cert(
        ca_cert.encode(), ca_key.encode(), METRICS_CN, days=2
    )
    pems = {
        "ca.crt": ca_cert,
        "ca.key": ca_key,
        # The PKI names the API bootstraps / issuance reads (cacert.pem + cacert.key).
        "cacert.pem": ca_cert,
        "cacert.key": ca_key,
        "server.crt": server_cert,
        "server.key": server_key,
        # An authenticated-but-unauthorized identity (not one of the three fixed
        # CNs) — used to assert such a cert is rejected at authorization.
        "client.crt": client_cert,
        "client.key": client_key,
        "admin.crt": admin_cert,
        "admin.key": admin_key,
        # The management gateway's ui-user bundle: it signs user assertions with
        # this key, which the backend verifies against the peer cert.
        "ui-user.crt": ui_cert,
        "ui-user.key": ui_key,
        # The Prometheus scrape identity (metrics role → /metrics/* only).
        "metrics.crt": metrics_cert,
        "metrics.key": metrics_key,
    }
    paths: dict[str, str] = {}
    for name, pem in pems.items():
        path = d / name
        path.write_text(pem)
        paths[name] = str(path)
    return paths
