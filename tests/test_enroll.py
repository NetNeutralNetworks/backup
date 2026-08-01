"""Gateway enrollment string tests (nc_backup.cli.enroll)."""

from __future__ import annotations

import stat

import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from nc_backup.cli import enroll
from nc_backup.cli.pki import bootstrap
from nc_backup.config import load_gateway_config


@pytest.fixture
def host(tmp_path):
    """A bootstrapped backup host: PKI + server cert naming `hv01.example.com`."""

    def make(name="hv01.example.com", root="host", extra_names=()):
        base = tmp_path / root
        return bootstrap(
            base / "tls",
            server_names=[name, *extra_names],
            hostname=name,
            pki_dir=base / "pki",
        )

    return make


@pytest.fixture
def gateway(tmp_path):
    """(config_path, mtls_dir) for a gateway with nothing enrolled yet."""
    cfg = tmp_path / "gateway" / "config.yaml"
    cfg.parent.mkdir(parents=True)
    return cfg, tmp_path / "gateway" / "mtls"


def _payload(resolved, **kw):
    return enroll.build(
        resolved.pki_dir,
        resolved.server_cert,
        port=kw.pop("port", 8443),
        **kw,
    )


def test_round_trip_installs_a_usable_server(host, gateway):
    resolved = host()
    cfg, mtls = gateway
    payload = _payload(resolved, configured_names=["hv01.example.com"])

    # the token survives a copy-paste that wrapped across lines
    token = enroll.encode(payload)
    entry = enroll.install(
        enroll.decode(f"{token[:40]}\n  {token[40:]}\n"), cfg, mtls_dir=mtls
    )

    assert entry.id == "hv01.example.com"
    assert str(entry.url) == "https://hv01.example.com:8443"
    servers = load_gateway_config(cfg).gateway.servers
    assert [s.id for s in servers] == ["hv01.example.com"]
    # the entry's paths are the bundle we just wrote, and it is the real material
    assert servers[0].cert.read_text() == resolved.gateway_cert.read_text()
    assert servers[0].key.read_text() == resolved.gateway_key.read_text()
    assert servers[0].cacert.read_text() == resolved.pki_ca_cert.read_text()


def test_bundle_is_written_with_locked_down_modes(host, gateway):
    resolved = host()
    cfg, mtls = gateway
    entry = enroll.install(_payload(resolved), cfg, mtls_dir=mtls)

    assert stat.S_IMODE(entry.key.stat().st_mode) == 0o600
    assert stat.S_IMODE(entry.cert.stat().st_mode) == 0o644
    assert stat.S_IMODE(entry.cert.parent.stat().st_mode) == 0o700


def test_url_defaults_to_first_configured_name_then_cert_cn(host):
    resolved = host(name="hv01.example.com", extra_names=["backup.example.com"])

    # tls.server_names wins, even though the CN is also a usable name
    first = _payload(
        resolved, configured_names=["backup.example.com", "hv01.example.com"]
    )
    assert first.url == "https://backup.example.com:8443"
    assert first.id == "backup.example.com" and first.label == "backup.example.com"

    # with none configured, fall back to the server cert's CN
    assert _payload(resolved).url == "https://hv01.example.com:8443"
    # an explicit --url still wins, and the port comes from the api config
    assert (
        _payload(resolved, url="https://hv01.example.com:9999", port=8443).url
        == "https://hv01.example.com:9999"
    )


def test_export_refuses_a_configured_name_the_cert_does_not_carry(host):
    """tls.server_names edited without re-issuing the server cert: caught here
    rather than as a 403 on every proxied request later."""
    resolved = host(name="hv01.example.com")
    with pytest.raises(enroll.EnrollmentError, match="certificate names"):
        _payload(resolved, configured_names=["renamed.example.com"])


def test_loopback_only_host_refuses_to_guess_a_url(host):
    resolved = host(name="localhost")
    with pytest.raises(enroll.EnrollmentError, match="loopback"):
        _payload(resolved)
    # ...but an explicit URL the cert covers is fine
    assert _payload(resolved, url="https://127.0.0.1:8443").url


def test_export_without_pki_points_at_pki_init(host, tmp_path):
    resolved = host()
    resolved.gateway_key.unlink()
    with pytest.raises(enroll.EnrollmentError, match="pki init"):
        _payload(resolved)


def _halve(token: str) -> str:
    """Half a token, kept a valid base64 length so decoding reaches the zlib stream
    (which is then incomplete) rather than stopping at a padding error."""
    blob = token[len(enroll.PREFIX) :]
    return enroll.PREFIX + blob[: (len(blob) // 2) // 4 * 4]


@pytest.mark.parametrize(
    "mangle, match",
    [
        (lambda t: t.replace(enroll.PREFIX, "nope1."), "not an enrollment string"),
        (lambda t: t + "!!!", "base64"),  # non-alphabet junk is not silently dropped
        (lambda t: t[:-4], "truncated or corrupt"),  # a clipped tail
        (_halve, "truncated or corrupt"),  # half a token: the zlib stream is short
    ],
)
def test_decode_rejects_malformed_tokens(host, mangle, match):
    token = enroll.encode(_payload(host()))
    with pytest.raises(enroll.EnrollmentError, match=match):
        enroll.decode(mangle(token))


def test_decode_rejects_another_format_version(host):
    payload = _payload(host())
    payload.v = 2
    with pytest.raises(enroll.EnrollmentError, match="unsupported enrollment format"):
        enroll.decode(enroll.encode(payload))


def test_validate_rejects_a_cert_from_another_host(host):
    """The case that matters: both CAs carry the default 'nc-backup CA' subject."""
    victim, attacker = host(root="a"), host(root="b", name="hv02.example.com")
    payload = _payload(victim)
    payload.cert = attacker.gateway_cert.read_text()
    payload.key = attacker.gateway_key.read_text()
    with pytest.raises(enroll.EnrollmentError, match="not issued by the bundled CA"):
        enroll.validate(payload)


def test_validate_rejects_a_key_that_is_not_the_certs(host):
    payload = _payload(host())
    payload.key = (
        ed25519.Ed25519PrivateKey.generate()
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode()
    )
    with pytest.raises(enroll.EnrollmentError, match="does not match"):
        enroll.validate(payload)


def test_validate_rejects_a_non_gateway_identity(host):
    resolved = host()
    payload = _payload(resolved)
    payload.cert = resolved.admin_cert.read_text()
    payload.key = resolved.admin_key.read_text()
    with pytest.raises(enroll.EnrollmentError, match="expected"):
        enroll.validate(payload)


def test_validate_rejects_a_cacert_that_is_not_a_ca(host):
    resolved = host()
    payload = _payload(resolved)
    payload.cacert = resolved.server_cert.read_text()
    with pytest.raises(enroll.EnrollmentError, match="not a CA certificate"):
        enroll.validate(payload)


@pytest.mark.parametrize(
    "url, match",
    [
        ("http://hv01.example.com:8443", "must be https"),
        ("https://elsewhere.example.com:8443", "certificate names"),
        ("https://", "no host"),
    ],
)
def test_validate_rejects_urls_the_backend_would_not_honor(host, url, match):
    payload = _payload(host())
    payload.url = url
    with pytest.raises(enroll.EnrollmentError, match=match):
        enroll.validate(payload)


@pytest.mark.parametrize("bad", ["../etc", "..", "HV01", ".hidden", "hv 01", "a/b"])
def test_validate_rejects_unsafe_ids(host, bad):
    payload = _payload(host())
    payload.id = bad
    with pytest.raises(enroll.EnrollmentError, match="invalid server id"):
        enroll.validate(payload)


def test_duplicate_id_is_rejected(host, gateway):
    resolved = host()
    cfg, mtls = gateway
    enroll.install(_payload(resolved), cfg, mtls_dir=mtls)
    with pytest.raises(enroll.EnrollmentError, match="already configured"):
        enroll.install(_payload(resolved), cfg, mtls_dir=mtls)


@pytest.mark.parametrize(
    "variant",
    [
        "https://HV01.example.com:8443",
        "https://hv01.example.com:8443/",
        "https://hv01.example.com:8443/?x=1",
    ],
)
def test_same_url_under_a_new_id_is_rejected(host, gateway, variant):
    resolved = host()
    cfg, mtls = gateway
    enroll.install(_payload(resolved), cfg, mtls_dir=mtls)

    second = _payload(resolved)
    second.id, second.url = "hv01b", variant
    with pytest.raises(enroll.EnrollmentError, match="added twice"):
        enroll.install(second, cfg, mtls_dir=mtls)


def test_same_host_by_another_name_is_caught_by_the_ca_fingerprint(host, gateway):
    resolved = host()
    cfg, mtls = gateway
    enroll.install(_payload(resolved), cfg, mtls_dir=mtls)

    # a second, genuinely different URL the same cert also covers
    again = _payload(resolved, url="https://127.0.0.1:8443")
    again.id = "hv01-alt"
    with pytest.raises(enroll.EnrollmentError, match="already trusted"):
        enroll.install(again, cfg, mtls_dir=mtls)

    enroll.install(again, cfg, mtls_dir=mtls, force=True)
    assert [s.id for s in load_gateway_config(cfg).gateway.servers] == [
        "hv01.example.com",
        "hv01-alt",
    ]


def test_a_second_host_enrolls_cleanly(host, gateway):
    cfg, mtls = gateway
    enroll.install(_payload(host(root="a")), cfg, mtls_dir=mtls)
    enroll.install(
        _payload(host(root="b", name="hv02.example.com")), cfg, mtls_dir=mtls
    )
    assert [s.id for s in load_gateway_config(cfg).gateway.servers] == [
        "hv01.example.com",
        "hv02.example.com",
    ]


def test_default_moves_to_the_newest_and_stays_unique(host, gateway):
    cfg, mtls = gateway
    enroll.install(_payload(host(root="a")), cfg, mtls_dir=mtls, make_default=True)
    enroll.install(
        _payload(host(root="b", name="hv02.example.com")),
        cfg,
        mtls_dir=mtls,
        make_default=True,
    )
    servers = load_gateway_config(cfg).gateway.servers
    assert [s.default for s in servers] == [False, True]


def test_nothing_is_written_when_the_entry_is_rejected(host, gateway):
    resolved = host()
    cfg, mtls = gateway
    enroll.install(_payload(resolved), cfg, mtls_dir=mtls)
    before = cfg.read_text()

    clash = _payload(resolved)
    with pytest.raises(enroll.EnrollmentError):
        enroll.install(clash, cfg, mtls_dir=mtls)
    assert cfg.read_text() == before


def test_install_preserves_the_co_resident_tls_section(host, gateway):
    cfg, mtls = gateway
    cfg.write_text(yaml.safe_dump({"tls": {"server_names": ["gw.example.com"]}}))
    enroll.install(_payload(host()), cfg, mtls_dir=mtls)

    data = yaml.safe_load(cfg.read_text())
    assert data["tls"]["server_names"] == ["gw.example.com"]
    assert len(data["gateway"]["servers"]) == 1


def test_install_into_an_api_config_is_rejected(host, gateway, tmp_path):
    """`--gateway-config` pointed at the API file: extra='forbid' catches it before
    anything is written."""
    api_cfg = tmp_path / "api.yaml"
    api_cfg.write_text(yaml.safe_dump({"backup_server": {"config": {}}}))
    _, mtls = gateway
    with pytest.raises(Exception, match="backup_server"):
        enroll.install(_payload(host()), api_cfg, mtls_dir=mtls)
    assert yaml.safe_load(api_cfg.read_text()) == {"backup_server": {"config": {}}}


def test_rm_drops_the_entry_and_its_managed_bundle(host, gateway):
    cfg, mtls = gateway
    entry = enroll.install(_payload(host()), cfg, mtls_dir=mtls)

    removed, deleted = enroll.remove(entry.id, cfg, mtls_dir=mtls)
    assert removed.id == entry.id
    assert deleted == entry.cert.parent and not deleted.exists()
    assert load_gateway_config(cfg).gateway.servers == []


def test_rm_leaves_a_bundle_it_does_not_manage(host, gateway, tmp_path):
    """A hand-configured entry pointing outside the mtls dir must never be deleted."""
    resolved = host()
    cfg, mtls = gateway
    enroll.install(_payload(resolved), cfg, mtls_dir=mtls)

    # rewrite the entry to point at the shared PKI, as a hand-edited config would
    service = load_gateway_config(cfg)
    service.gateway.servers[0].cert = resolved.gateway_cert
    service.gateway.servers[0].key = resolved.gateway_key
    service.gateway.servers[0].cacert = resolved.pki_ca_cert
    cfg.write_text(yaml.safe_dump(service.model_dump(mode="json")))

    _, deleted = enroll.remove("hv01.example.com", cfg, mtls_dir=mtls)
    assert deleted is None
    assert resolved.gateway_cert.is_file()


def test_rm_of_an_unknown_server_is_an_error(gateway):
    cfg, mtls = gateway
    cfg.write_text(yaml.safe_dump({"gateway": {"servers": []}}))
    with pytest.raises(enroll.EnrollmentError, match="no server"):
        enroll.remove("nope", cfg, mtls_dir=mtls)
