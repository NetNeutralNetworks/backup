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


def test_parser_wires_subcommands():
    parser = client.build_parser()
    health = parser.parse_args(["health"])
    assert health.func is client._crud and health.path_template == "/health"
    status = parser.parse_args(["status"])
    assert status.func is client._crud and status.path_template == "/api/v1/status"
    get_whole = parser.parse_args(["config", "get"])
    assert get_whole.func is client._cmd_config_get and get_whole.section is None
    assert parser.parse_args(["config", "get", "backup"]).section == "backup"

    set_section = parser.parse_args(["config", "set", "backup", "--json", "{}"])
    assert set_section.func is client._cmd_config_set
    assert (set_section.section, set_section.json) == ("backup", "{}")
    set_whole = parser.parse_args(["config", "set", "--file", "c.yaml"])
    assert set_whole.section is None and set_whole.file == "c.yaml"


def test_parser_wires_crud_groups():
    parser = client.build_parser()

    a = parser.parse_args(["clusters", "list"])
    assert a.func is client._crud and a.method == "GET"
    assert a.path_template == "/api/v1/clusters"

    a = parser.parse_args(["clusters", "add", "--json", "{}"])
    assert (
        a.method == "POST" and a.path_template == "/api/v1/clusters" and a.json == "{}"
    )

    a = parser.parse_args(["clusters", "rm", "c1"])
    assert a.method == "DELETE" and a.path_template == "/api/v1/clusters/{name}"
    assert a.name == "c1"

    a = parser.parse_args(["hypervisors", "get", "c1", "hv1"])
    assert a.path_template == "/api/v1/clusters/{cluster}/hypervisors/{name}"
    assert (a.cluster, a.name) == ("c1", "hv1")

    a = parser.parse_args(["vms", "add", "c1", "--json", "{}"])
    assert a.method == "POST" and a.path_template == "/api/v1/clusters/{cluster}/vms"
    assert a.cluster == "c1"

    a = parser.parse_args(["vms", "update", "c1", "u-1", "--file", "vm.yaml"])
    assert a.path_template == "/api/v1/clusters/{cluster}/vms/{uuid}"
    assert (a.cluster, a.uuid, a.file) == ("c1", "u-1", "vm.yaml")


def test_parser_wires_backup_locate_jobs():
    parser = client.build_parser()

    b = parser.parse_args(
        ["backup", "u-1", "--level", "full", "--at", "2026-08-01T02:00"]
    )
    assert b.func is client._cmd_backup and b.uuid == ["u-1"] and b.level == "full"
    assert b.at == "2026-08-01T02:00"

    loc = parser.parse_args(["locate", "u-1"])
    assert loc.func is client._crud and loc.uuid == "u-1"
    assert loc.path_template == "/api/v1/vms/{uuid}/location"


def test_parser_wires_mounts():
    parser = client.build_parser()

    a = parser.parse_args(["mounts", "list"])
    assert a.func is client._cmd_mounts_list and a.uuid is None

    a = parser.parse_args(["mounts", "open", "u-1", "r", "c", "--point", "p1"])
    assert a.func is client._cmd_mounts_open
    assert (a.uuid, a.rotation, a.chain, a.point) == ("u-1", "r", "c", "p1")

    a = parser.parse_args(["mounts", "ls", "m1", "etc"])
    assert a.func is client._cmd_mounts_ls and (a.id, a.path) == ("m1", "etc")

    a = parser.parse_args(["mounts", "download", "m1", "etc/hosts", "-o", "out.bin"])
    assert a.func is client._cmd_mounts_download
    assert a.paths == ["etc/hosts"] and a.output == "out.bin"

    assert parser.parse_args(["mounts", "get", "m1"]).func is client._cmd_mounts_get
    stream = parser.parse_args(["mounts", "stream", "m1"])
    assert stream.func is client._cmd_mounts_stream
    assert parser.parse_args(["mounts", "close", "m1"]).func is client._cmd_mounts_close


def test_mounts_cli_paths(monkeypatch):
    captured = {}

    def fake_req(args, method, path, **kw):
        captured.update(method=method, path=path, kwargs=kw)
        return httpx.Response(200, json={})

    monkeypatch.setattr(client, "_api_request", fake_req)
    parser = client.build_parser()

    args = parser.parse_args(["mounts", "list", "u-1"])
    assert args.func(args) == 0
    assert captured["path"] == "/api/v1/mounts"
    assert captured["kwargs"]["params"] == {"uuid": "u-1"}

    args = parser.parse_args(["mounts", "open", "u-1", "r", "c", "--repository", "r2"])
    assert args.func(args) == 0
    assert captured["method"] == "POST" and captured["path"] == "/api/v1/mounts"
    assert captured["kwargs"]["json"] == {
        "uuid": "u-1",
        "rotation": "r",
        "chain": "c",
        "repository": "r2",
    }

    args = parser.parse_args(["mounts", "ls", "m 1", "etc"])
    assert args.func(args) == 0
    assert captured["path"] == "/api/v1/mounts/m%201/ls"  # mount id is URL-quoted
    assert captured["kwargs"]["params"] == {"path": "etc"}

    args = parser.parse_args(["mounts", "close", "m1"])
    assert args.func(args) == 0
    assert captured["method"] == "DELETE" and captured["path"] == "/api/v1/mounts/m1"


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


def test_parser_wires_cleanup():
    parser = client.build_parser()
    a = parser.parse_args(["cleanup"])
    assert a.func is client._cmd_cleanup and a.force is False
    assert parser.parse_args(["cleanup", "--force"]).force is True


def test_parser_wires_orphans():
    parser = client.build_parser()

    a = parser.parse_args(["orphans", "list"])
    assert a.func is client._crud and a.path_template == "/api/v1/orphans"

    a = parser.parse_args(["orphans", "prune", "u-1", "--force"])
    assert a.func is client._cmd_orphans_prune
    assert a.uuid == "u-1" and a.force is True

    assert parser.parse_args(["jobs", "list"]).func is client._cmd_jobs_list
    g = parser.parse_args(["jobs", "get", "j1"])
    assert g.func is client._cmd_jobs_get and g.id == "j1"
    c = parser.parse_args(["jobs", "cancel", "j1", "j2"])
    assert c.func is client._cmd_jobs_cancel and c.ids == ["j1", "j2"]
    assert parser.parse_args(["jobs", "stream", "j1"]).func is client._cmd_jobs_stream


def test_parser_wires_backups_restore_storage():
    parser = client.build_parser()

    a = parser.parse_args(["backups", "list", "u-1"])
    assert a.func is client._cmd_backups_list and a.uuid == "u-1"
    a = parser.parse_args(["backups", "get", "u-1", "r", "c"])
    assert a.func is client._cmd_backups_get and (a.rotation, a.chain) == ("r", "c")
    a = parser.parse_args(["backups", "rm", "u-1", "r", "c", "--force"])
    assert a.func is client._cmd_backups_rm and a.force is True

    a = parser.parse_args(
        [
            "restore",
            "u-1",
            "--pool",
            "default",
            "--mode",
            "files_only",
            "--disk",
            "vda",
            "--disk",
            "vdb",
        ]
    )
    assert (
        a.func is client._cmd_restore and a.pool == "default" and a.mode == "files_only"
    )
    assert (a.uuid, a.disks) == (["u-1"], ["vda", "vdb"])

    v = parser.parse_args(["verify", "u-1", "--rotation", "r", "--chain", "c", "-f"])
    assert v.func is client._cmd_verify
    assert (v.uuid, v.rotation, v.chain, v.follow) == ("u-1", "r", "c", True)

    assert parser.parse_args(["storage"]).uuid is None
    assert parser.parse_args(["storage", "u-1"]).uuid == "u-1"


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
        disks=None,
    )
    base.update(kw)
    return _args(**base)


def test_restore_list_pools_hits_endpoint(monkeypatch):
    captured = {}

    def fake_req(args, method, path, **kw):
        captured.update(method=method, path=path)
        return httpx.Response(200, json=[])

    monkeypatch.setattr(client, "_api_request", fake_req)
    rc = client._cmd_restore(
        _restore_args(list="pools", target_cluster="c1", target="hv1")
    )
    assert rc == 0
    assert captured["method"] == "GET"
    assert captured["path"] == "/api/v1/clusters/c1/hypervisors/hv1/pools"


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
        *("--offering", "o-1", "--template", "t-1"),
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


def test_audit_sends_only_set_filters(monkeypatch):
    captured = {}

    def fake_req(args, method, path, **kw):
        captured.update(method=method, path=path, params=kw.get("params"))
        return httpx.Response(200, json=[])

    monkeypatch.setattr(client, "_api_request", fake_req)
    rc = client._cmd_audit(
        _args(actor="alice", action=None, category="config", since=None, limit=50)
    )
    assert rc == 0
    assert captured["method"] == "GET" and captured["path"] == "/api/v1/audit"
    assert captured["params"] == {"actor": "alice", "category": "config", "limit": 50}


def test_restore_sends_target_cluster(monkeypatch):
    captured = {}

    def fake_req(args, method, path, **kw):
        captured.update(json=kw.get("json"))
        return httpx.Response(202, json={"id": "abc123"})

    monkeypatch.setattr(client, "_api_request", fake_req)
    client._cmd_restore(_restore_args(pool="default", target_cluster="c2"))
    assert captured["json"]["target_cluster"] == "c2"


def test_restore_without_pool_leaves_it_to_the_server(monkeypatch):
    captured = {}

    def fake_req(args, method, path, **kw):
        captured.update(json=kw.get("json"))
        return httpx.Response(202, json={"id": "abc123"})

    monkeypatch.setattr(client, "_api_request", fake_req)
    assert client._cmd_restore(_restore_args()) == 0
    assert "pool" not in captured["json"]


def test_restore_sends_pool_not_output_path(monkeypatch):
    captured = {}

    def fake_req(args, method, path, **kw):
        captured.update(method=method, path=path, json=kw.get("json"))
        return httpx.Response(202, json={"id": "abc123"})

    monkeypatch.setattr(client, "_api_request", fake_req)
    rc = client._cmd_restore(
        _restore_args(pool="default", target="hv1", rotation="r", chain="c")
    )
    assert rc == 0
    assert captured["method"] == "POST"
    assert captured["json"]["pool"] == "default"
    assert "output_path" not in captured["json"]


def test_crud_path_templating_and_method(monkeypatch):
    # _crud formats the path from parsed args and picks up the body for writes.
    captured = {}

    def fake_request(args, method, path, **kwargs):
        captured.update(method=method, path=path, kwargs=kwargs)
        return httpx.Response(200, json={})

    monkeypatch.setattr(client, "_api_request", fake_request)
    parser = client.build_parser()

    args = parser.parse_args(["vms", "get", "c1", "u-1"])
    client._crud(args)
    assert captured["method"] == "GET"
    assert captured["path"] == "/api/v1/clusters/c1/vms/u-1"
    assert "json" not in captured["kwargs"]

    args = parser.parse_args(["vms", "add", "c1", "--json", '{"uuid":"u-2"}'])
    client._crud(args)
    assert captured["method"] == "POST"
    assert captured["path"] == "/api/v1/clusters/c1/vms"
    assert captured["kwargs"]["json"] == {"uuid": "u-2"}


# ---- url / cert resolution --------------------------------------------------


def test_base_url_defaults_when_url_omitted():
    # nbctl talks to one server; no --url → the localhost default.
    assert client._base_url(_args()) == client.DEFAULT_URL


def test_explicit_flags_override_defaults():
    args = _args(url="https://override:9", cert="/x.crt", key="/x.key")
    assert client._base_url(args) == "https://override:9"
    assert client._client_identity(args) == ("/x.crt", "/x.key")


def test_hostkeys_cli_paths_and_selectors(monkeypatch):
    captured = {}

    def fake_request(args, method, path, **kwargs):
        captured.update(method=method, path=path, kwargs=kwargs)
        return httpx.Response(200, json={})

    monkeypatch.setattr(client, "_api_request", fake_request)
    parser = client.build_parser()

    args = parser.parse_args(["hostkeys", "scan", "--cluster", "c1"])
    assert args.func(args) == 0
    assert captured["method"] == "POST"
    assert captured["path"] == "/api/v1/hostkeys/scan"
    assert captured["kwargs"]["json"] == {"cluster": "c1"}

    args = parser.parse_args(["hostkeys", "list"])
    assert args.func(args) == 0 and captured["path"] == "/api/v1/hostkeys"

    args = parser.parse_args(["hostkeys", "pending"])
    assert args.func(args) == 0 and captured["path"] == "/api/v1/hostkeys/pending"

    args = parser.parse_args(["hostkeys", "confirm", "SHA256:abc", "SHA256:def"])
    assert args.func(args) == 0
    assert captured["path"] == "/api/v1/hostkeys/confirm"
    assert captured["kwargs"]["json"] == {"fingerprints": ["SHA256:abc", "SHA256:def"]}

    args = parser.parse_args(["hostkeys", "reject", "--host", "hv1.example.com"])
    assert args.func(args) == 0
    assert captured["path"] == "/api/v1/hostkeys/reject"
    assert captured["kwargs"]["json"] == {"host": "hv1.example.com"}

    args = parser.parse_args(["hostkeys", "confirm", "--all"])
    assert args.func(args) == 0
    assert captured["kwargs"]["json"] == {"all": True}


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
    def __init__(self, lines):
        self._lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def stream(self, method, url):
        return _FakeResponse(self._lines)


def _run_stream(monkeypatch, terminal_status, *, reflect_status):
    lines = [
        'data: {"type": "line", "data": "working"}',
        f'data: {{"type": "status", "data": "{terminal_status}"}}',
    ]
    monkeypatch.setattr(client, "_transport", lambda args: ("https://x", {}))
    monkeypatch.setattr(client.httpx, "Client", lambda **kw: _FakeClient(lines))
    return client._stream_sse(
        _args(), "/api/v1/jobs/j1/stream", reflect_status=reflect_status
    )


def test_stream_reflects_failed_status_as_nonzero(monkeypatch):
    assert _run_stream(monkeypatch, "failed", reflect_status=True) == 1


def test_stream_reflects_cancelled_status_as_nonzero(monkeypatch):
    assert _run_stream(monkeypatch, "cancelled", reflect_status=True) == 1


def test_stream_succeeded_status_is_zero(monkeypatch):
    assert _run_stream(monkeypatch, "succeeded", reflect_status=True) == 0


def test_stream_skipped_status_is_zero(monkeypatch):
    # A below-threshold skip is not a failure.
    assert _run_stream(monkeypatch, "skipped", reflect_status=True) == 0


def test_stream_without_reflect_ignores_status(monkeypatch):
    # The global events stream must not map a job status to the exit code.
    assert _run_stream(monkeypatch, "failed", reflect_status=False) == 0


def test_backup_follow_streams_the_started_job(monkeypatch):
    # `backup --follow` triggers the job, then streams that job's id — no
    # fragile shell id-extraction needed.
    resp = httpx.Response(
        202, json={"mode": "started", "job": {"id": "abc123", "status": "queued"}}
    )
    monkeypatch.setattr(client, "_api_request", lambda *a, **k: resp)
    streamed = {}

    def fake_stream(args, path, *, reflect_status=False):
        streamed["path"] = path
        streamed["reflect_status"] = reflect_status
        return 0

    monkeypatch.setattr(client, "_stream_sse", fake_stream)
    rc = client._cmd_backup(_args(uuid=["u-4"], level="full", follow=True))
    assert rc == 0
    assert streamed["path"] == "/api/v1/jobs/abc123/stream"
    assert streamed["reflect_status"] is True  # followed job's status sets exit code


def test_backup_without_follow_does_not_stream(monkeypatch):
    resp = httpx.Response(202, json={"mode": "started", "job": {"id": "abc123"}})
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
        return httpx.Response(202, json={"mode": "scheduled", "oneoff": {"id": "o1"}})

    monkeypatch.setattr(client, "_api_request", fake_req)
    called = []
    monkeypatch.setattr(client, "_stream_sse", lambda *a, **k: called.append(1))
    rc = client._cmd_backup(
        _args(uuid=["u-4"], level=None, at="2026-08-01T02:00", follow=True)
    )
    assert rc == 0
    assert captured["path"] == "/api/v1/schedules/oneoff"
    assert captured["json"] == {"uuid": "u-4", "run_at": "2026-08-01T02:00"}
    assert not called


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
    """A `/`, `..` or `?` in an argument never sends a request to another route."""
    paths = []

    def fake_req(args, method, path, **kw):
        paths.append((method, path))
        return httpx.Response(200, json={})

    monkeypatch.setattr(client, "_api_request", fake_req)
    parser = client.build_parser()
    for argv in (
        ["backups", "rm", "../../clusters/c1", "2026-12", "chain-1?x=1", "--force"],
        ["vms", "get", "c1", "../../config"],
    ):
        args = parser.parse_args(argv)
        args.func(args)
    assert paths == [
        (
            "DELETE",
            "/api/v1/vms/..%2F..%2Fclusters%2Fc1/backups/2026-12/chain-1%3Fx%3D1",
        ),
        ("GET", "/api/v1/clusters/c1/vms/..%2F..%2Fconfig"),
    ]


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
    from nc_backup import config

    cfg = _pki_cfg(tmp_path)

    assert client._cmd_tls_init(_tls_args(cfg)) == 0
    for f in ("server.pem", "server.key", "cacert.pem"):
        assert (config.tls_dir() / f).is_file()

    cert_before = config.server_cert().read_bytes()
    assert client._cmd_tls_init(_tls_args(cfg)) == 0  # re-run: idempotent no-op
    assert config.server_cert().read_bytes() == cert_before


def test_pki_init_generates_and_is_idempotent(tmp_path):
    from nc_backup import config

    cfg = _pki_cfg(tmp_path)
    pki = config.pki_dir()

    assert client._cmd_pki_init(_pki_args(cfg)) == 0
    # the client CA + the three fixed client certs land in the private PKI dir
    for f in (
        "cacert.pem",
        "admin.pem",
        "gateway.pem",
        "nc-backup-metrics.pem",
    ):
        assert (pki / f).is_file()
    assert not (pki / "cacert.key").exists()  # issuance key is discarded
    # the server cert is tls init's business — nothing lands in the tls dir,
    # so the gateway bundle (which needs the server CA) is not staged yet
    assert not config.tls_dir().exists()
    assert not (config.gateway_mtls_dir() / "gateway.pem").exists()

    ca_before = (pki / "cacert.pem").read_bytes()
    assert client._cmd_pki_init(_pki_args(cfg)) == 0  # re-run
    assert (pki / "cacert.pem").read_bytes() == ca_before  # no overwrite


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


def test_parser_wires_gateway_config():
    parser = client.build_parser()
    a = parser.parse_args(["gateway", "config", "drift"])
    assert a.func is client._cmd_gateway_config_drift and a.servers == []
    a = parser.parse_args(
        ["gateway", "config", "set", "--servers", "a,b", '{"system": {}}']
    )
    assert a.func is client._cmd_gateway_config_set
    assert a.servers == ["a,b"] and a.body == '{"system": {}}'
    # a write demands an explicit server list
    with pytest.raises(SystemExit):
        parser.parse_args(["gateway", "config", "set", "{}"])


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
