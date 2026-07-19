import argparse
import ssl

import httpx2 as httpx
import pytest

from nc_backup.cli import client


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


def test_transport_defaults_to_https_localhost():
    base, kwargs = client._transport(_args())
    assert base == "https://localhost:8443"
    assert isinstance(kwargs["verify"], ssl.SSLContext)


def test_transport_insecure_disables_verification():
    _, kwargs = client._transport(_args(insecure=True))
    ctx = kwargs["verify"]
    assert ctx.verify_mode == ssl.CERT_NONE and ctx.check_hostname is False


def test_where_uses_url_or_default():
    assert client._where(_args()) == "https://localhost:8443"
    assert client._where(_args(url="https://h:9/")) == "https://h:9"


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
    assert parser.parse_args(["health"]).func is client._cmd_health
    assert parser.parse_args(["status"]).func is client._cmd_status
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

    b = parser.parse_args(["backup", "u-1", "--level", "full"])
    assert b.func is client._cmd_backup and b.uuid == "u-1" and b.level == "full"

    loc = parser.parse_args(["locate", "u-1"])
    assert loc.func is client._cmd_locate and loc.uuid == "u-1"


def test_parser_wires_cleanup():
    parser = client.build_parser()
    a = parser.parse_args(["cleanup"])
    assert a.func is client._cmd_cleanup and a.delete is False
    assert parser.parse_args(["cleanup", "--delete"]).delete is True


def test_parser_wires_orphans():
    parser = client.build_parser()

    a = parser.parse_args(["orphans", "list"])
    assert a.func is client._cmd_orphans_list

    a = parser.parse_args(["orphans", "prune", "u-1", "--force"])
    assert a.func is client._cmd_orphans_prune
    assert a.uuid == "u-1" and a.force is True

    assert parser.parse_args(["jobs", "list"]).func is client._cmd_jobs_list
    g = parser.parse_args(["jobs", "get", "j1"])
    assert g.func is client._cmd_jobs_get and g.id == "j1"
    assert parser.parse_args(["jobs", "cancel", "j1"]).func is client._cmd_jobs_cancel
    assert parser.parse_args(["jobs", "stream", "j1"]).func is client._cmd_jobs_stream


def test_parser_wires_backups_restore_storage():
    parser = client.build_parser()

    a = parser.parse_args(["backups", "list", "u-1"])
    assert a.func is client._cmd_backups_list and a.uuid == "u-1"
    a = parser.parse_args(["backups", "show", "u-1", "r", "c"])
    assert a.func is client._cmd_backups_show and (a.rotation, a.chain) == ("r", "c")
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
    assert a.disks == ["vda", "vdb"]

    v = parser.parse_args(["verify", "u-1", "--rotation", "r", "--chain", "c", "-f"])
    assert v.func is client._cmd_verify
    assert (v.uuid, v.rotation, v.chain, v.follow) == ("u-1", "r", "c", True)

    assert parser.parse_args(["storage"]).uuid is None
    assert parser.parse_args(["storage", "u-1"]).uuid == "u-1"


def _restore_args(**kw):
    base = dict(
        uuid="u-1",
        pool=None,
        list_pools=False,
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
    rc = client._cmd_restore(_restore_args(list_pools=True, target="hv1"))
    assert rc == 0
    assert captured["method"] == "GET"
    assert captured["path"] == "/api/v1/vms/u-1/restore-pools?target_hypervisor=hv1"


def test_restore_list_pools_with_cluster(monkeypatch):
    captured = {}

    def fake_req(args, method, path, **kw):
        captured.update(path=path)
        return httpx.Response(200, json=[])

    monkeypatch.setattr(client, "_api_request", fake_req)
    client._cmd_restore(
        _restore_args(list_pools=True, target_cluster="c2", target="hv1")
    )
    assert captured["path"] == (
        "/api/v1/vms/u-1/restore-pools?target_cluster=c2&target_hypervisor=hv1"
    )


def test_restore_sends_target_cluster(monkeypatch):
    captured = {}

    def fake_req(args, method, path, **kw):
        captured.update(json=kw.get("json"))
        return httpx.Response(202, json={"id": "abc123"})

    monkeypatch.setattr(client, "_api_request", fake_req)
    client._cmd_restore(_restore_args(pool="default", target_cluster="c2"))
    assert captured["json"]["target_cluster"] == "c2"


def test_restore_requires_pool(monkeypatch):
    def _boom(*a, **k):
        raise AssertionError("no request should be sent")

    monkeypatch.setattr(client, "_api_request", _boom)
    assert client._cmd_restore(_restore_args()) == 2  # neither --pool nor --list-pools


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


# ---- config-based server/cert resolution ------------------------------------


def _write_service(tmp_path, servers, default_idx=None):
    import yaml

    srvs = []
    for i, (sid, url) in enumerate(servers):
        srvs.append(
            {
                "id": sid,
                "label": sid,
                "url": url,
                "cert": f"/certs/{sid}.crt",
                "key": f"/certs/{sid}.key",
                "cacert": "/certs/ca.crt",
                "default": (i == default_idx),
            }
        )
    data = {"management": {"servers": srvs}}
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(data))
    return p


def test_server_default_resolution(tmp_path):
    p = _write_service(
        tmp_path, [("a", "https://a:8443"), ("b", "https://b:8443")], default_idx=1
    )
    args = _args(config=str(p), server=None)
    assert client._base_url(args) == "https://b:8443"  # marked default
    assert client._client_identity(args) == ("/certs/b.crt", "/certs/b.key")


def test_server_explicit_and_first_fallback(tmp_path):
    p = _write_service(tmp_path, [("a", "https://a:8443"), ("b", "https://b:8443")])
    assert client._base_url(_args(config=str(p), server="a")) == "https://a:8443"
    # no default marked → first
    assert client._base_url(_args(config=str(p), server=None)) == "https://a:8443"


def test_explicit_flags_override_config(tmp_path):
    p = _write_service(tmp_path, [("a", "https://a:8443")])
    args = _args(
        config=str(p),
        server=None,
        url="https://override:9",
        cert="/x.crt",
        key="/x.key",
    )
    assert client._base_url(args) == "https://override:9"
    assert client._client_identity(args) == ("/x.crt", "/x.key")


def test_unknown_server_errors(tmp_path):
    p = _write_service(tmp_path, [("a", "https://a:8443")])
    import pytest

    with pytest.raises(SystemExit):
        client._base_url(_args(config=str(p), server="nope"))


def test_no_config_falls_back(tmp_path):
    args = _args(config=str(tmp_path / "absent.yaml"), server=None)
    assert client._base_url(args) == client.DEFAULT_URL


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
        lambda *a, **k: httpx.Response(200, json=[changed]),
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
    resp = httpx.Response(202, json={"id": "abc123", "status": "queued"})
    monkeypatch.setattr(client, "_api_request", lambda *a, **k: resp)
    streamed = {}

    def fake_stream(args, path, *, reflect_status=False):
        streamed["path"] = path
        streamed["reflect_status"] = reflect_status
        return 0

    monkeypatch.setattr(client, "_stream_sse", fake_stream)
    rc = client._cmd_backup(_args(uuid="u-4", level="full", follow=True))
    assert rc == 0
    assert streamed["path"] == "/api/v1/jobs/abc123/stream"
    assert streamed["reflect_status"] is True  # followed job's status sets exit code


def test_backup_without_follow_does_not_stream(monkeypatch):
    resp = httpx.Response(202, json={"id": "abc123"})
    monkeypatch.setattr(client, "_api_request", lambda *a, **k: resp)
    called = []
    monkeypatch.setattr(client, "_stream_sse", lambda *a, **k: called.append(1))
    client._cmd_backup(_args(uuid="u-4", level="full", follow=False))
    assert not called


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


# ---- local PKI commands (pki init / pki issue) ------------------------------


def _pki_cfg(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        f"tls:\n"
        f"  cert: {tmp_path}/tls/server.pem\n"
        f"  key: {tmp_path}/tls/server.key\n"
        f"  cacert: {tmp_path}/tls/cacert.pem\n"
        f"backup_server:\n"
        f"  config:\n"
        f"    system:\n"
        f"      pki: {tmp_path}/pki\n"
        f"    api:\n"
        f"      admin_cn: nc-backup-admin\n"
    )
    return cfg


def _pki_args(cfg, **kw):
    import argparse

    base = dict(
        config=str(cfg),
        raw=False,
        cn=None,
        san=None,
        days=365,
        authorize=False,
        out_dir=None,
    )
    base.update(kw)
    return argparse.Namespace(**base)


def test_pki_init_generates_and_is_idempotent(tmp_path, monkeypatch):
    cfg = _pki_cfg(tmp_path)
    monkeypatch.setattr(client, "DEFAULT_MGMT_MTLS_DIR", tmp_path / "mgmt")

    assert client._cmd_pki_init(_pki_args(cfg)) == 0
    for f in ("cacert.pem", "cacert.key", "admin.pem", "ui-user.pem"):
        assert (tmp_path / "pki" / f).is_file()
    for f in ("server.pem", "server.key", "cacert.pem"):
        assert (tmp_path / "tls" / f).is_file()
    assert (tmp_path / "mgmt" / "ui-user.pem").is_file()

    ca_before = (tmp_path / "pki" / "cacert.pem").read_bytes()
    assert client._cmd_pki_init(_pki_args(cfg)) == 0  # re-run
    assert (tmp_path / "pki" / "cacert.pem").read_bytes() == ca_before  # no overwrite


def test_pki_issue_writes_bundle_and_authorizes(tmp_path, monkeypatch):
    import yaml

    cfg = _pki_cfg(tmp_path)
    monkeypatch.setattr(client, "DEFAULT_MGMT_MTLS_DIR", tmp_path / "mgmt")
    client._cmd_pki_init(_pki_args(cfg))

    rc = client._cmd_pki_issue(
        _pki_args(
            cfg, cn="dash.internal", authorize=True, out_dir=str(tmp_path / "out")
        )
    )
    assert rc == 0
    assert (tmp_path / "out" / "dash.internal.pem").is_file()
    key = tmp_path / "out" / "dash.internal.key"
    assert key.is_file()
    import stat

    assert stat.S_IMODE(key.stat().st_mode) == 0o600  # private key locked down
    allowed = yaml.safe_load(cfg.read_text())["backup_server"]["config"]["api"][
        "allowed_clients"
    ]
    assert allowed == ["dash.internal"]


def test_pki_issue_refuses_admin_cn(tmp_path, monkeypatch):
    cfg = _pki_cfg(tmp_path)
    monkeypatch.setattr(client, "DEFAULT_MGMT_MTLS_DIR", tmp_path / "mgmt")
    client._cmd_pki_init(_pki_args(cfg))
    assert client._cmd_pki_issue(_pki_args(cfg, cn="nc-backup-admin")) == 2


def test_pki_issue_refuses_ui_cn(tmp_path, monkeypatch):
    # The management UI's identity is reserved (owned by `pki init`).
    cfg = _pki_cfg(tmp_path)
    monkeypatch.setattr(client, "DEFAULT_MGMT_MTLS_DIR", tmp_path / "mgmt")
    client._cmd_pki_init(_pki_args(cfg))
    assert client._cmd_pki_issue(_pki_args(cfg, cn="nc-backup-ui")) == 2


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
