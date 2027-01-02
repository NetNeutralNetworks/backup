import argparse
import pathlib
import ssl

import httpx2 as httpx
import pytest

from nc_backup import config
from nc_backup.cli import client


@pytest.fixture
def admin_ca(certs) -> str:
    """The CA cert where the CLI looks for it by default."""
    path = config.ca_cert()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(pathlib.Path(certs["cacert.pem"]).read_text())
    return str(path)


def _args(**overrides):
    ns = argparse.Namespace(
        url=None,
        verbose=False,
        raw=False,
        cert=None,
        key=None,
        cacert=None,
        server_cert=None,
        insecure=False,
    )
    ns.__dict__.update(overrides)
    return ns


def test_transport_defaults_to_https_localhost(admin_ca):
    base, kwargs = client._transport(_args())
    assert base == "https://localhost:8443"
    assert isinstance(kwargs["verify"], ssl.SSLContext)


def test_transport_fails_closed_without_a_ca():
    """No CA on disk must not silently fall back to the system trust store."""
    with pytest.raises(SystemExit, match="no CA certificate"):
        client._transport(_args())


def test_transport_insecure_disables_verification():
    _, kwargs = client._transport(_args(insecure=True))
    ctx = kwargs["verify"]
    assert ctx.verify_mode == ssl.CERT_NONE and ctx.check_hostname is False


def test_render_table_aligns_and_counts_lists():
    rows = [
        {"name": "c1", "vms": [1, 2, 3]},
        {"name": "cluster-two", "vms": []},
    ]
    out = client._render_table(rows, ["name", "vms"])
    lines = out.splitlines()
    assert lines[0].split() == ["name", "vms"]
    assert set(lines[1]) <= {"-", " "}  # separator row
    # list value rendered as a count; columns aligned to the widest cell
    assert "cluster-two" in lines[3] and lines[3].rstrip().endswith("0")
    assert lines[2].rstrip().endswith("3")


def test_emit_table_uses_curated_columns(capsys):
    resp = httpx.Response(200, json=[{"id": "j1", "status": "ok", "extra": "hide"}])
    rc = client._emit(_args(table=True, table_columns=["id", "status"]), resp)
    out = capsys.readouterr().out
    assert rc == 0
    assert "id" in out and "status" in out and "extra" not in out


def test_emit_table_falls_back_for_scalars(capsys):
    # a list of non-dicts isn't tabular → falls back to JSON
    resp = httpx.Response(200, json=["a", "b"])
    client._emit(_args(table=True), resp)
    assert '"a"' in capsys.readouterr().out


def test_emit_pretty_prints_sorted_json(capsys):
    response = httpx.Response(200, json={"b": 1, "a": 2})
    rc = client._emit(_args(), response)
    out = capsys.readouterr().out
    assert rc == 0
    # sort_keys=True → "a" appears before "b"
    assert out.index('"a"') < out.index('"b"')


def test_emit_raw_prints_verbatim(capsys):
    response = httpx.Response(200, text='{"x":1}')
    rc = client._emit(_args(raw=True), response)
    out = capsys.readouterr().out
    assert rc == 0
    assert out.strip() == '{"x":1}'


def test_emit_returns_nonzero_on_error_status():
    response = httpx.Response(500, json={"detail": "boom"})
    assert client._emit(_args(), response) == 1


_WIRES = [
    (["health"], "GET", "/health", {}),
    (["status"], "GET", "/api/v1/status", {}),
    (["config", "get"], "GET", "/api/v1/config", {}),
    (["config", "get", "backup"], "GET", "/api/v1/config/backup", {}),
    (
        ["config", "set", "backup", "--json", "{}"],
        "PUT",
        "/api/v1/config/backup",
        {"json": {}},
    ),
    (["clusters", "list"], "GET", "/api/v1/clusters", {}),
    (
        ["clusters", "add", "--json", '{"name": "c1"}'],
        "POST",
        "/api/v1/clusters",
        {"json": {"name": "c1"}},
    ),
    (["clusters", "rm", "c1"], "DELETE", "/api/v1/clusters/c1", {}),
    (["hypervisors", "list", "c1"], "GET", "/api/v1/clusters/c1/hypervisors", {}),
    (
        ["hypervisors", "get", "c1", "hv1"],
        "GET",
        "/api/v1/clusters/c1/hypervisors/hv1",
        {},
    ),
    (["vms", "get", "c1", "u-1"], "GET", "/api/v1/clusters/c1/vms/u-1", {}),
    (
        ["vms", "add", "c1", "--json", '{"uuid": "u-2"}'],
        "POST",
        "/api/v1/clusters/c1/vms",
        {"json": {"uuid": "u-2"}},
    ),
    (
        ["vms", "update", "c1", "u-1", "--json", '{"threshold": "1MB"}'],
        "PUT",
        "/api/v1/clusters/c1/vms/u-1",
        {"json": {"threshold": 1_000_000}},
    ),
    (["vms", "rm", "c1", "u-1"], "DELETE", "/api/v1/clusters/c1/vms/u-1", {}),
    (["locate", "u-1"], "GET", "/api/v1/vms/u-1/location", {}),
    (
        ["backup", "u-1", "--level", "full", "--at", "2026-08-01T02:00"],
        "POST",
        "/api/v1/schedules/oneoff",
        {"json": {"uuid": "u-1", "level": "full", "run_at": "2026-08-01T02:00"}},
    ),
    (  # an empty time is no "now": the server refuses it
        ["backup", "u-1", "--at", ""],
        "POST",
        "/api/v1/schedules/oneoff",
        {"json": {"uuid": "u-1", "run_at": ""}},
    ),
    (
        ["jobs", "list", "--status", "failed"],
        "GET",
        "/api/v1/jobs",
        {"params": {"status": "failed"}},
    ),
    (["jobs", "get", "j1"], "GET", "/api/v1/jobs/j1", {}),
    (["jobs", "log", "j1"], "GET", "/api/v1/jobs/j1/log", {}),
    (["jobs", "cancel", "j1"], "POST", "/api/v1/jobs/j1/cancel", {}),
    (
        ["jobs", "stream", "j1"],
        "SSE",
        "/api/v1/jobs/j1/stream",
        {"reflect_status": True},
    ),
    (["events"], "SSE", "/api/v1/jobs/stream", {}),
    (["backups", "list"], "GET", "/api/v1/backups", {}),
    (["backups", "list", "u-1"], "GET", "/api/v1/vms/u-1/backups", {}),
    (
        ["backups", "get", "u-1", "r", "c"],
        "GET",
        "/api/v1/vms/u-1/backups/r/c",
        {"params": {}},
    ),
    (
        ["backups", "rm", "u-1", "r", "c", "--force"],
        "DELETE",
        "/api/v1/vms/u-1/backups/r/c",
        {"params": {"force": "true"}},
    ),
    (["orphans", "list"], "GET", "/api/v1/orphans", {}),
    (
        ["orphans", "prune", "u-1", "--force"],
        "DELETE",
        "/api/v1/vms/u-1/backups",
        {"params": {"force": "true"}},
    ),
    (["cleanup"], "POST", "/api/v1/cleanup", {"params": {}}),  # dry run
    (["cleanup", "--force"], "POST", "/api/v1/cleanup", {"params": {"force": "true"}}),
    (["mounts", "list", "u-1"], "GET", "/api/v1/mounts", {"params": {"uuid": "u-1"}}),
    (
        ["mounts", "open", "u-1", "r", "c", "--point", "p1", "--repository", "r2"],
        "POST",
        "/api/v1/mounts",
        {
            "json": {
                "uuid": "u-1",
                "rotation": "r",
                "chain": "c",
                "point": "p1",
                "repository": "r2",
            }
        },
    ),
    (["mounts", "get", "m1"], "GET", "/api/v1/mounts/m1", {}),
    (
        ["mounts", "ls", "m 1", "etc"],
        "GET",
        "/api/v1/mounts/m%201/ls",
        {"params": {"path": "etc"}},
    ),
    (["mounts", "stream", "m1"], "SSE", "/api/v1/mounts/m1/stream", {}),
    (["mounts", "close", "m1"], "DELETE", "/api/v1/mounts/m1", {}),
    (
        ["restore", "u-1", "--mode", "files_only", "--disk", "vda", "--disk", "vdb"],
        "POST",
        "/api/v1/vms/u-1/restore",
        {"json": {"mode": "files_only", "redefine": False, "disks": ["vda", "vdb"]}},
    ),
    (
        ["verify", "u-1", "--rotation", "r", "--chain", "c"],
        "POST",
        "/api/v1/vms/u-1/verify",
        {"json": {"rotation": "r", "chain": "c"}},
    ),
    (["storage"], "GET", "/api/v1/repositories", {}),
    (["storage", "u-1"], "GET", "/api/v1/vms/u-1/storage", {}),
    (
        ["audit", "--actor", "alice", "--category", "config", "--limit", "50"],
        "GET",
        "/api/v1/audit",
        {"params": {"actor": "alice", "category": "config", "limit": 50}},
    ),
    (
        ["hostkeys", "scan", "--cluster", "c1"],
        "POST",
        "/api/v1/hostkeys/scan",
        {"json": {"cluster": "c1"}},
    ),
    (["hostkeys", "list"], "GET", "/api/v1/hostkeys", {}),
    (["hostkeys", "pending"], "GET", "/api/v1/hostkeys/pending", {}),
    (
        ["hostkeys", "confirm", "SHA256:abc", "SHA256:def"],
        "POST",
        "/api/v1/hostkeys/confirm",
        {"json": {"fingerprints": ["SHA256:abc", "SHA256:def"]}},
    ),
    (
        ["hostkeys", "reject", "--host", "hv1.example.com"],
        "POST",
        "/api/v1/hostkeys/reject",
        {"json": {"host": "hv1.example.com"}},
    ),
    (
        ["hostkeys", "confirm", "--all"],
        "POST",
        "/api/v1/hostkeys/confirm",
        {"json": {"all": True}},
    ),
]


@pytest.mark.parametrize(
    ("argv", "method", "path", "kw"), _WIRES, ids=[" ".join(w[0]) for w in _WIRES]
)
def test_command_sends_its_request(monkeypatch, argv, method, path, kw):
    calls = []

    def fake_req(args, method, path, **kw):
        calls.append((method, path, kw))
        return httpx.Response(200, json={})

    def fake_stream(args, path, **kw):
        calls.append(("SSE", path, kw))
        return 0

    monkeypatch.setattr(client, "_api_request", fake_req)
    monkeypatch.setattr(client, "_stream_sse", fake_stream)
    args = client.build_parser().parse_args(argv)
    assert args.func(args) == 0
    assert calls == [(method, path, kw)]


def test_gateway_config_set_requires_servers():
    with pytest.raises(SystemExit):
        client.build_parser().parse_args(["gateway", "config", "set", "{}"])


class _FakeDownloadResponse:
    def __init__(self, chunks, headers):
        self.status_code = 200
        self.headers = headers
        self._chunks = chunks

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_bytes(self):
        return iter(self._chunks)


class _FakeDownloadClient:
    def __init__(self, chunks, headers):
        self._response = _FakeDownloadResponse(chunks, headers)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def stream(self, method, url, params=None):
        return self._response


def test_mounts_download_writes_file_and_refuses_overwrite(
    tmp_path, monkeypatch, capsys
):
    # Server-suggested filename is reduced to its basename (no path steering);
    # an existing file is never overwritten.
    headers = {"content-disposition": 'attachment; filename="../evil.tar.gz"'}
    monkeypatch.setattr(client, "_transport", lambda args: ("https://x", {}))
    monkeypatch.setattr(
        client.httpx,
        "Client",
        lambda **kw: _FakeDownloadClient([b"ab", b"cd"], headers),
    )
    monkeypatch.chdir(tmp_path)
    parser = client.build_parser()
    args = parser.parse_args(["mounts", "download", "m1", "etc/hosts"])
    assert args.func(args) == 0
    assert (tmp_path / "evil.tar.gz").read_bytes() == b"abcd"
    assert not (tmp_path.parent / "evil.tar.gz").exists()
    assert args.func(args) == 1  # same name again → refused
    assert "already exists" in capsys.readouterr().err


def _restore_args(**kw):
    base = dict(
        uuid=["u-1"],
        pool=None,
        disk_pools=None,
        list=None,
        name=None,
        nics=None,
        domain=None,
        account=None,
        project=None,
        offering=None,
        template=None,
        check=False,
        target=None,
        target_cluster=None,
        rotation=None,
        chain=None,
        until=None,
        mode="define",
        redefine=False,
        start=False,
        disks=None,
    )
    base.update(kw)
    return _args(**base)


def test_restore_list_pools_resolves_owner(monkeypatch):
    # No explicit target: resolve the VM's current owner via /location, then
    # query that host's pools.
    calls = []

    def fake_req(args, method, path, **kw):
        calls.append(path)
        if path.endswith("/location"):
            return httpx.Response(200, json={"cluster": "c1", "hypervisor": "hvX"})
        return httpx.Response(200, json=[])

    monkeypatch.setattr(client, "_api_request", fake_req)
    rc = client._cmd_restore(_restore_args(list="pools"))
    assert rc == 0
    assert calls == [
        "/api/v1/vms/u-1/location",
        "/api/v1/clusters/c1/hypervisors/hvX/pools",
    ]


def _restore_cli(monkeypatch, *argv, answer=None):
    """Run `nbctl restore …` against a recorded API; the calls it made."""
    calls = []

    def fake_req(args, method, path, **kw):
        calls.append((method, path, kw.get("json") or kw.get("params")))
        return httpx.Response(200, json=answer or {})

    monkeypatch.setattr(client, "_api_request", fake_req)
    args = client.build_parser().parse_args(["restore", *argv])
    return args.func(args), calls


def test_restore_sends_what_the_new_vm_differs_in(monkeypatch):
    rc, calls = _restore_cli(
        monkeypatch,
        "u-1",
        *("--name", "web-copy", "--pool", "a", "--disk-pool", "vdb=fast"),
        *("--nic", "2=network:lab,ip=10.0.0.5", "--nic", "1,keep-mac"),
        *("--mode", "new_vm", "--domain", "d-1", "--account", "acme"),
        *("--offering", "o-1", "--template", "t-1", "--target-cluster", "c2"),
    )
    assert rc == 0
    assert calls == [
        (
            "POST",
            "/api/v1/vms/u-1/restore",
            {
                "mode": "new_vm",
                "redefine": False,
                "pool": "a",
                "pools": {"vdb": "fast"},
                "name": "web-copy",
                "owner": {"domain": "d-1", "account": "acme"},
                "offering": "o-1",
                "template": "t-1",
                "target_cluster": "c2",
                "nics": [
                    {"nic": 1, "network": "lab", "ip": "10.0.0.5"},
                    {"nic": 0, "keep_mac": True},
                ],
            },
        )
    ]


@pytest.mark.parametrize("nic", ["0=bridge:br0", "x", "1=br0", "1,mac", "1=bridge:"])
def test_restore_refuses_a_malformed_nic(nic, capsys):
    with pytest.raises(SystemExit):
        client.build_parser().parse_args(["restore", "u-1", "--nic", nic])
    assert "--nic" in capsys.readouterr().err


def test_restore_check_starts_nothing_and_fails_when_refused(monkeypatch, capsys):
    refused = {"ok": False, "error": "no such pool", "hypervisor": None}
    rc, calls = _restore_cli(monkeypatch, "u-1", "--check", answer=refused)
    assert rc == 1 and [path for _, path, _ in calls] == [
        "/api/v1/vms/u-1/restore/check"
    ]
    rc, _ = _restore_cli(monkeypatch, "u-1", "--check", answer={"ok": True})
    assert rc == 0


def test_restore_asks_for_the_new_vm_to_be_started(monkeypatch):
    rc, calls = _restore_cli(monkeypatch, "u-1", "--pool", "a", "--start")
    assert rc == 0 and calls[0][2] == {
        "mode": "define",
        "redefine": False,
        "start": True,
        "pool": "a",
    }


def test_restore_of_several_vms_is_one_batch(monkeypatch, capsys):
    rc, calls = _restore_cli(monkeypatch, "u-1", "u-2", "--mode", "files_only")
    body = {"mode": "files_only", "redefine": False}
    assert rc == 0 and calls == [
        (
            "POST",
            "/api/v1/restores/batch",
            {"restores": [{"uuid": "u-1", **body}, {"uuid": "u-2", **body}]},
        )
    ]
    for one in (["--name", "x"], ["--check"], ["--list", "pools"]):
        rc, calls = _restore_cli(monkeypatch, "u-1", "u-2", *one)
        assert rc == 2 and calls == []


def test_restore_lists_what_a_target_offers(monkeypatch, capsys):
    where = ("--target-cluster", "c1", "--target", "hv1")
    for what, path, params in (
        ("pools", "/hypervisors/hv1/pools", None),
        ("rbd-pools", "/hypervisors/hv1/pools", {"kind": "rbd"}),
        ("bridges", "/hypervisors/hv1/networks", None),
        ("domains", "/cloudstack/domains", None),
        ("offerings", "/cloudstack/offerings", None),
    ):
        rc, calls = _restore_cli(monkeypatch, "u-1", "--list", what, *where)
        assert rc == 0 and calls == [("GET", f"/api/v1/clusters/c1{path}", params)]
    rc, calls = _restore_cli(
        monkeypatch,
        "u-1",
        "--list",
        "networks",
        "--target-cluster",
        "z",
        "--project",
        "p-1",
    )
    assert calls == [
        ("GET", "/api/v1/clusters/z/cloudstack/networks", {"project": "p-1"})
    ]
    rc, calls = _restore_cli(
        monkeypatch, "u-1", "--list", "templates", "--target-cluster", "z"
    )
    assert calls == [("GET", "/api/v1/clusters/z/cloudstack/templates", None)]
    rc, calls = _restore_cli(
        monkeypatch, "u-1", "--list", "source", "--rotation", "r", "--chain", "c"
    )
    assert calls == [("GET", "/api/v1/vms/u-1/backups/r/c/source", None)]
    rc, calls = _restore_cli(monkeypatch, "u-1", "--list", "source")
    assert rc == 2 and calls == []


# ---- url / cert resolution --------------------------------------------------


def test_client_identity_key_defaults_to_the_cert():
    assert client._client_identity(_args(cert="/x.pem")) == ("/x.pem", "/x.pem")
    assert client._client_identity(_args(cert="/x.crt", key="/x.key")) == (
        "/x.crt",
        "/x.key",
    )


def test_hostkeys_cli_requires_exactly_one_selector(monkeypatch, capsys):
    monkeypatch.setattr(
        client, "_api_request", lambda *a, **k: httpx.Response(200, json={})
    )
    parser = client.build_parser()
    for argv in (
        ["hostkeys", "confirm"],  # nothing selected
        ["hostkeys", "confirm", "SHA256:x", "--all"],  # two selectors
        ["hostkeys", "reject", "--host", "h", "--all"],
    ):
        args = parser.parse_args(argv)
        assert args.func(args) == 2
        assert "exactly one" in capsys.readouterr().err


def test_hostkeys_cli_warns_on_changed_keys(monkeypatch, capsys):
    changed = {
        "host": "hv1.example.com",
        "key_type": "ssh-ed25519",
        "fingerprint": "SHA256:new",
        "old_fingerprint": "SHA256:old",
        "status": "changed",
        "hypervisor": "hv1",
        "key": "QQ==",
        "scanned_at": "t0",
    }
    monkeypatch.setattr(
        client,
        "_api_request",
        lambda *a, **k: httpx.Response(200, json={"pending": [changed]}),
    )
    parser = client.build_parser()
    args = parser.parse_args(["hostkeys", "pending"])
    assert args.func(args) == 0
    err = capsys.readouterr().err
    assert "CHANGED" in err and "SHA256:old" in err and "MITM" in err


def test_ssh_key_show_prints_the_key_line(monkeypatch, capsys):
    body = {"public_key": "ssh-ed25519 AAAA nc-backup", "fingerprint": "SHA256:x"}
    monkeypatch.setattr(
        client, "_api_request", lambda *a, **k: httpx.Response(200, json=body)
    )
    args = client.build_parser().parse_args(["ssh-key", "show"])
    assert args.func(args) == 0
    assert capsys.readouterr().out == "ssh-ed25519 AAAA nc-backup\n"

    body = {"public_key": None, "fingerprint": None}
    assert args.func(args) == 1
    assert "ssh-key init" in capsys.readouterr().err


class _FakeResponse:
    def __init__(self, lines, status_code=200):
        self.status_code = status_code
        self._lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_lines(self):
        return iter(self._lines)

    def read(self):
        return b""


class _FakeClient:
    def __init__(self, lines, status_code):
        self._response = _FakeResponse(lines, status_code)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def stream(self, method, url):
        return self._response


@pytest.mark.parametrize(
    ("http_status", "job_status", "reflect", "rc"),
    [
        (200, "failed", True, 1),
        (200, "cancelled", True, 1),
        (200, "succeeded", True, 0),
        (200, "skipped", True, 0),  # a below-threshold skip is not a failure
        (200, "failed", False, 0),  # the global events stream ignores job status
        (404, "succeeded", True, 1),
    ],
)
def test_stream_exit_code(monkeypatch, http_status, job_status, reflect, rc):
    lines = [
        'data: {"type": "line", "data": "working"}',
        f'data: {{"type": "status", "data": "{job_status}"}}',
    ]
    monkeypatch.setattr(client, "_transport", lambda args: ("https://x", {}))
    monkeypatch.setattr(
        client.httpx, "Client", lambda **kw: _FakeClient(lines, http_status)
    )
    assert (
        client._stream_sse(_args(), "/api/v1/jobs/j1/stream", reflect_status=reflect)
        == rc
    )


def test_backup_follow_streams_the_started_job(monkeypatch):
    # `backup --follow` triggers the job, then streams that job's id — no
    # fragile shell id-extraction needed.
    resp = httpx.Response(202, json={"id": "abc123", "status": "queued"})
    asked = {}

    def fake_req(args, method, path, **kw):
        asked.update(path=path, json=kw.get("json"))
        return resp

    monkeypatch.setattr(client, "_api_request", fake_req)
    streamed = {}

    def fake_stream(args, path, *, reflect_status=False):
        streamed["path"] = path
        streamed["reflect_status"] = reflect_status
        return 0

    monkeypatch.setattr(client, "_stream_sse", fake_stream)
    rc = client._cmd_backup(_args(uuid=["u-4"], level="full", follow=True))
    assert rc == 0
    assert asked == {"path": "/api/v1/vms/u-4/backup", "json": {"level": "full"}}
    assert streamed["path"] == "/api/v1/jobs/abc123/stream"
    assert streamed["reflect_status"] is True  # followed job's status sets exit code


def test_backup_without_follow_does_not_stream(monkeypatch):
    resp = httpx.Response(202, json={"id": "abc123"})
    monkeypatch.setattr(client, "_api_request", lambda *a, **k: resp)
    called = []
    monkeypatch.setattr(client, "_stream_sse", lambda *a, **k: called.append(1))
    client._cmd_backup(_args(uuid=["u-4"], level="full", follow=False))
    assert not called


def test_backup_at_sends_run_at_and_does_not_stream(monkeypatch):
    # `backup --at <future>` schedules a one-off; there is no live job to follow.
    captured = {}

    def fake_req(args, method, path, **kw):
        captured.update(path=path, json=kw.get("json"))
        return httpx.Response(202, json={"id": "o1", "status": "pending"})

    monkeypatch.setattr(client, "_api_request", fake_req)
    called = []
    monkeypatch.setattr(client, "_stream_sse", lambda *a, **k: called.append(1))
    at = "2026-08-01T02:00"
    assert client._cmd_backup(_args(uuid=["u-4"], level=None, at=at)) == 0
    assert captured["path"] == "/api/v1/schedules/oneoff"
    assert captured["json"] == {"uuid": "u-4", "run_at": at}
    # A one-off has no job yet, so there is none to follow.
    captured.clear()
    assert client._cmd_backup(_args(uuid=["u-4"], level=None, at=at, follow=True)) == 2
    assert not captured and not called


def test_backup_of_several_vms_is_one_batch(monkeypatch):
    captured = {}

    def fake_req(args, method, path, **kw):
        captured.update(path=path, json=kw.get("json"))
        return httpx.Response(202, json={"oneoffs": []})

    monkeypatch.setattr(client, "_api_request", fake_req)
    assert client._cmd_backup(_args(uuid=["u-4", "u-5"], level="full")) == 0
    assert captured["path"] == "/api/v1/schedules/oneoff/batch"
    assert captured["json"] == {"uuids": ["u-4", "u-5"], "level": "full"}
    # A batch starts no job right away, so there is none to follow.
    captured.clear()
    assert client._cmd_backup(_args(uuid=["u-4", "u-5"], level=None, follow=True)) == 2
    assert not captured


def test_arguments_stay_one_path_segment(monkeypatch):
    paths = []

    def handle(request):
        paths.append((request.method, request.url.raw_path))
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        client, "_transport", lambda args: ("https://api", {"transport": transport})
    )
    assert client.main(["backups", "rm", "u", "r", "c?x=1", "--force"]) == 0
    assert client.main(["clusters", "get", "a b#c"]) == 0
    assert paths == [
        ("DELETE", b"/api/v1/vms/u/backups/r/c%3Fx%3D1?force=true"),
        ("GET", b"/api/v1/clusters/a%20b%23c"),
    ]

    paths.clear()
    for argv in (
        ["jobs", "get", ".."],
        ["jobs", "cancel", "j1", ".."],
        ["config", "get", "."],
        ["vms", "get", "c1", "../../config"],
        ["backups", "rm", "u", "r", "..", "--force"],
        ["mounts", "close", ""],
        ["storage", ""],
    ):
        with pytest.raises(SystemExit, match="invalid URL path segment"):
            client.main(argv)
    assert not paths


def test_cancel_of_several_jobs_tries_each(monkeypatch, capsys):
    paths = []

    def fake_req(args, method, path, **kw):
        paths.append((method, path))
        if "j2" in path:
            return httpx.Response(409, json={"detail": "job 'j2' has already finished"})
        return httpx.Response(202, json={"status": "cancelling", "id": path})

    monkeypatch.setattr(client, "_api_request", fake_req)
    assert client._cmd_jobs_cancel(_args(ids=["j1", "j2", "j3"])) == 1
    assert paths == [("POST", f"/api/v1/jobs/{i}/cancel") for i in ("j1", "j2", "j3")]
    assert "already finished" in capsys.readouterr().out


def test_parse_size_units():
    assert client.parse_size("1024") == 1024
    assert client.parse_size("1MB") == 1_000_000
    assert client.parse_size("2.3GB") == 2_300_000_000
    assert client.parse_size("500K") == 500_000
    assert client.parse_size("1MiB") == 1_048_576
    assert client.parse_size(" 10 gib ") == 10 * 1024**3


def test_parse_size_rejects_garbage():
    for bad in ("", "abc", "1XB", "MB"):
        with pytest.raises(ValueError):
            client.parse_size(bad)


def test_normalize_sizes_converts_threshold_string():
    assert client._normalize_sizes({"uuid": "u", "threshold": "1MB"}) == {
        "uuid": "u",
        "threshold": 1_000_000,
    }
    # already numeric / absent / null → untouched
    assert client._normalize_sizes({"threshold": 5}) == {"threshold": 5}
    assert client._normalize_sizes({"threshold": None}) == {"threshold": None}
    assert client._normalize_sizes({"uuid": "u"}) == {"uuid": "u"}
    assert client._normalize_sizes([{"threshold": "1MB"}]) == [
        {"threshold": "1MB"}
    ]  # list body: skipped


# ---- local cert commands (tls init, pki init) --------------------------------


def _pki_cfg(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("tls:\n  server_names: []\n")
    return cfg


def _pki_args(cfg, **kw):
    import argparse

    base = dict(config=str(cfg), raw=False)
    base.update(kw)
    return argparse.Namespace(**base)


def _tls_args(cfg, **kw):
    from nc_backup import config

    base = dict(
        gateway_config=str(config.gateway_config_path()),
        name=[],
        days=None,
        force=False,
    )
    base.update(kw)
    return _pki_args(cfg, **base)


def test_tls_init_generates_and_is_idempotent(tmp_path):
    from cryptography import x509

    from nc_backup import config

    cfg = tmp_path / "config.yaml"
    cfg.write_text("tls:\n  server_names: [api.example.com]\n")
    gw = tmp_path / "gateway.yaml"
    gw.write_text("tls:\n  server_names: [gw.example.com]\n")
    args = _tls_args(cfg, gateway_config=str(gw))

    assert client._cmd_tls_init(args) == 0
    for f in ("server.pem", "server.key", "cacert.pem"):
        assert (config.tls_dir() / f).is_file()
    cert = x509.load_pem_x509_certificate(config.server_cert().read_bytes())
    sans = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    # both configs' names: the cert serves the API and the gateway
    assert {"api.example.com", "gw.example.com"} <= set(
        sans.value.get_values_for_type(x509.DNSName)
    )

    cert_before = config.server_cert().read_bytes()
    assert client._cmd_tls_init(args) == 0  # re-run: idempotent no-op
    assert config.server_cert().read_bytes() == cert_before


def test_pki_init_stages_the_gateway_bundle_once_tls_exists(tmp_path):
    from nc_backup import config

    cfg = _pki_cfg(tmp_path)
    assert client._cmd_tls_init(_tls_args(cfg)) == 0
    assert client._cmd_pki_init(_pki_args(cfg)) == 0

    mtls = config.gateway_mtls_dir()
    assert (mtls / "gateway.pem").is_file()
    # the staged trust anchor is the server CA, not the client CA
    assert (mtls / "cacert.pem").read_bytes() == config.ca_cert().read_bytes()


def test_pki_init_reports_a_partial_pki_without_clobbering_it(tmp_path):
    from nc_backup import config

    cfg = _pki_cfg(tmp_path)
    pki = config.pki_dir()
    assert client._cmd_pki_init(_pki_args(cfg)) == 0

    ca_before = (pki / "cacert.pem").read_bytes()
    (pki / "admin.pem").unlink()

    assert client._cmd_pki_init(_pki_args(cfg)) == 1
    assert (pki / "cacert.pem").read_bytes() == ca_before


def test_load_body_reports_malformed_input_cleanly():
    # Bad YAML/JSON must raise ValueError (→ clean CLI error), not a traceback.
    import pytest

    bad_json = argparse.Namespace(json="{not: valid", file=None)
    with pytest.raises(ValueError):
        client._load_body(bad_json)
    bad_yaml_file = argparse.Namespace(json=None, file=None)
    # Feed malformed YAML via stdin.
    import io
    import sys as _sys

    old = _sys.stdin
    _sys.stdin = io.StringIO("key: [unclosed\n")
    try:
        with pytest.raises(ValueError):
            client._load_body(bad_yaml_file)
    finally:
        _sys.stdin = old


def test_config_set_exits_cleanly_on_bad_body(monkeypatch):
    # _cmd_config_set must return 2 (not raise) and send no request.
    def _boom(*a, **k):
        raise AssertionError("no request should be sent")

    monkeypatch.setattr(client, "_api_request", _boom)
    args = _args(section=None, json="{bad: [", file=None)
    assert client._cmd_config_set(args) == 2


# ---- gateway config drift|set (fleet writes over enrollment bundles) --------


@pytest.mark.parametrize(
    ("body", "match"),
    [
        ("{not json", "invalid JSON"),
        ('{"backup": {"retention": null}}', "null is not allowed"),
        ('{"runner": {"backup_command": "x"}}', "runner"),
        ('{"api": {"rbac": {}}}', "api"),
        ("{}", "empty patch"),
        (
            '{"notifications": {"provider": '
            '{"type": "jira_service_management", "api_key": "***"}}}',
            "redaction placeholder",
        ),
    ],
)
def test_gateway_config_set_rejects_bad_bodies_before_any_io(body, match):
    # Every rejection happens before bundles are read or a request is built.
    args = argparse.Namespace(body=body, servers=["a"], gateway_config="/nope")
    with pytest.raises(SystemExit, match=match):
        client._cmd_gateway_config_set(args)


def test_redacted_body_masks_declared_secrets():
    content = (
        b'{"notifications": {"provider": '
        b'{"type": "jira_service_management", "api_key": "REAL-KEY"}}}'
    )
    out = client._redacted_body(content)
    assert "REAL-KEY" not in out and "***" in out
    # non-JSON bodies pass through untouched
    assert client._redacted_body(b"plain text") == "plain text"
