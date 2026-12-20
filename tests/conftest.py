"""Shared test fixtures/helpers.

- `certs`: one session-scoped throwaway PKI for every TLS test, generated
  in-process with nc_backup.ca itself (no openssl subprocess; one shared
  PKI per session keeps TLS tests uniform and cheap).
- `fake_locate`: canonical discovery stub — the VM lives on the first
  hypervisor and its domain name is its uuid. Import it from conftest instead
  of redefining it per test file.
- `json_log`: a stub-script line that logs like the virtnbd* tools' `--json`.
"""

from __future__ import annotations

import json
import os
import shlex

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.routing import Match

from nc_backup.hypervisor import discovery, hostkeys
from nc_backup.cli.ca import generate_ca, issue_client_cert, issue_server_cert
from nc_backup.config import ADMIN_CN, METRICS_CN, GATEWAY_CN
from nc_backup.hypervisor.discovery import DomainLocation
from nc_backup.jobs.manager import JobManager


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
    first=None,
):
    """discovery.locate stand-in: first hypervisor wins, name == uuid."""
    return DomainLocation(hypervisor=hypervisors[0], name=uuid, state="shut off")


async def restore_refusal(submit) -> str:
    """Why the restore `submit` awaits was refused: at once, when the request
    or the repository shows it, else as the reason its job failed with."""
    try:
        job = await submit
    except Exception as exc:
        return str(exc)
    await job.done.wait()
    assert job.status == "failed", job.status
    return job.error


@pytest.fixture(autouse=True)
def _isolated_paths(monkeypatch, tmp_path_factory):
    """Point the fixed path tree and the state dir at per-test tmp dirs.

    Every service-owned location (PKI, TLS, mtls bundles, qemu dirs, configs)
    hangs off NC_BACKUP_ROOT; the job/history DB off NC_BACKUP_STATE_DIR. The
    real defaults (/etc/ncubed/nc-backup, /var/lib/nc-backup) are neither
    writable in tests nor to be shared across them.
    """
    monkeypatch.setenv("NC_BACKUP_ROOT", str(tmp_path_factory.mktemp("root")))
    monkeypatch.setenv("NC_BACKUP_STATE_DIR", str(tmp_path_factory.mktemp("state")))


def json_record(message: str, level: str = "INFO", **extra: str) -> str:
    """One `--json` log record, as virtnbdbackup/virtnbdrestore/virtnbdmap emit."""
    return json.dumps(
        {
            "time": "[2026-01-01 00:00:00]",
            "level": level,
            "name": "root",
            "module": "virtnbdbackup",
            "function": "main",
            "thread": "main",
            "message": message,
            **extra,
        }
    )


def json_log(message: str, level: str = "INFO") -> str:
    """A shell line for a stub tool: log one `--json` record to stderr."""
    return f"echo {shlex.quote(json_record(message, level))} >&2\n"


@pytest.fixture(scope="session")
def _stub_tools(tmp_path_factory):
    tools = tmp_path_factory.mktemp("tools")
    (tools / "virsh").symlink_to("/bin/false")
    return tools


@pytest.fixture(autouse=True)
def _trust_in_process(monkeypatch):
    """In-process TestClient calls to the API act as a superuser; a test that
    checks the production default sets `trust_in_process` back to False."""
    from nc_backup.auth import security

    monkeypatch.setattr(security, "trust_in_process", True)


@pytest.fixture(autouse=True)
def _isolate_hypervisors(request, monkeypatch, _stub_tools):
    """Keep inventory and NBD probes local. Per-test virsh stubs take precedence."""
    if request.node.path.parent.name == "lab":
        return
    monkeypatch.setenv("PATH", str(_stub_tools), prepend=os.pathsep)
    probe = JobManager._nbd_port_free

    async def local_only(host, port):
        if host not in ("127.0.0.1", "::1", "localhost"):
            return True
        return await probe(host, port)

    monkeypatch.setattr(JobManager, "_nbd_port_free", staticmethod(local_only))


@pytest.fixture(autouse=True)
def _no_real_disk_sizes(monkeypatch):
    """The free-space guard estimates a full/copy backup's size via
    `virsh domblkinfo`. Stub it so unit tests don't shell out to a real
    (absent) hypervisor; tests that exercise the guard set the volume usage
    and reservations explicitly instead.
    """
    monkeypatch.setattr(discovery, "disk_sizes", lambda *a, **k: {})


@pytest.fixture(autouse=True)
def _no_real_list_disks(monkeypatch, request):
    """A backup lists the VM's disks (`virsh dumpxml`) to pick its engine. Stub
    it to "no disks" (→ virtnbd) so unit tests don't shell out; a call that
    brings its own `runner` still reaches the real function, and so do the lab
    tests, which have a hypervisor.
    """
    if request.node.path.parent.name == "lab":
        return
    real = discovery.list_disks

    def list_disks(*args, **kwargs):
        return real(*args, **kwargs) if kwargs.get("runner") else []

    monkeypatch.setattr(discovery, "list_disks", list_disks)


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

    monkeypatch.setattr(hostkeys, "make_runner", guard)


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
        ca_cert.encode(), ca_key.encode(), GATEWAY_CN, days=2
    )
    metrics_cert, metrics_key = issue_client_cert(
        ca_cert.encode(), ca_key.encode(), METRICS_CN, days=2
    )
    pems = {
        "ca.crt": ca_cert,
        "ca.key": ca_key,
        # The name the API's PKI dir uses for the CA cert.
        "cacert.pem": ca_cert,
        "server.crt": server_cert,
        "server.key": server_key,
        # An authenticated-but-unauthorized identity (not one of the three fixed
        # CNs) — used to assert such a cert is rejected at authorization.
        "client.crt": client_cert,
        "client.key": client_key,
        "admin.crt": admin_cert,
        "admin.key": admin_key,
        # The gateway's client bundle: it signs user assertions with
        # this key, which the backend verifies against the peer cert.
        "gateway.crt": ui_cert,
        "gateway.key": ui_key,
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


class FakeCloudStack:
    """Stands in for `cloudstack.Api`: one VM, the volumes and the zone's
    pools; `lists` answers any other list command. Every call that changes
    state is kept in `jobs`; one in `refuse`, by its command or (command, id),
    fails."""

    def __init__(self, vm=None, volumes=(), pools=(), refuse=(), lists=None):
        self._vm, self.volumes, self.pools = vm, list(volumes), list(pools)
        self.refuse, self.jobs = set(refuse), []
        self.lists, self.asked = lists or {}, []

    def __call__(self, server, *, timeout):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def vm(self, uuid):
        return self._vm if self._vm and self._vm["id"] == uuid else None

    async def list(self, command, key, **params):
        if command == "listStoragePools":
            return self.pools
        if command == "listHosts" and command not in self.lists:
            return [{"zonename": "dc1", "ueficapability": True}]
        if command in self.lists:
            self.asked.append((command, params))
            return self.lists[command]
        assert command == "listVolumes", command
        of = params["virtualmachineid"]
        return [v for v in self.volumes if v.get("virtualmachineid") == of]

    async def job(self, command, **params):
        from nc_backup.virtual_infrastructure.cloudstack import CloudStackError

        self.jobs.append((command, params))
        if command in self.refuse or (command, params.get("id")) in self.refuse:
            raise CloudStackError(f"{command}: refused")
        if command == "importVolume":
            return {"volume": {"id": f"vol-{len(self.jobs)}"}}
        if command == "deployVirtualMachine":
            empty = {"id": "empty", "name": "ROOT-9", "state": "Allocated"}
            self.volumes.append({**empty, "virtualmachineid": "new", "deviceid": 0})
            return {"virtualmachine": {"id": "new"}}
        return {}


_DECLARED: dict[tuple[str, str], set[int]] = {}


@pytest.fixture(autouse=True)
def _errors_are_declared(monkeypatch):
    """Every error the backup API answers a test with is one its schema
    declares for that operation."""
    from nc_backup.routers import ALL_ROUTERS

    send = TestClient.request

    def checked(self, method, url, *args, **kwargs):
        response = send(self, method, url, *args, **kwargs)
        app = self.app
        if response.status_code < 400 or not isinstance(app, FastAPI):
            return response
        if not _DECLARED:
            for path, item in app.openapi()["paths"].items():
                for verb, operation in item.items():
                    _DECLARED[verb, path] = set(map(int, operation["responses"]))
        scope = {"type": "http", "path": response.request.url.path, "method": method}
        for route in (r for router in ALL_ROUTERS for r in router.routes):
            if route.matches(scope)[0] is Match.FULL:
                declared = _DECLARED.get((method.lower(), route.path), set())
                assert response.status_code in declared, (
                    f"{method} {route.path} answered {response.status_code}: "
                    f"declare it with errors() ({sorted(declared)} are)"
                )
                break
        return response

    monkeypatch.setattr(TestClient, "request", checked)
