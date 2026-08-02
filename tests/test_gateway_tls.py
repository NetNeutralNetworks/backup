"""The gateway's own HTTPS certificate (nbctl gateway tls init)."""

from __future__ import annotations

import datetime
import stat

import pytest
from cryptography import x509
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from nc_backup import config
from nc_backup.cli.pki import GatewayTlsError, bootstrap_gateway_tls, bootstrap
from nc_backup.config import GATEWAY_LEAF_DAYS
from nc_backup.serve import _require_tls_present


@pytest.fixture
def paths():
    """The fixed tls paths under the ambient (per-test) root."""
    return config.server_cert(), config.server_key(), config.ca_cert()


def _leaf(result):
    return x509.load_pem_x509_certificate(result.cert.read_bytes())


def test_issues_a_server_cert_from_its_own_ca(paths):
    cert, key, cacert = paths
    result = bootstrap_gateway_tls(
        hostname="gw.example.com", server_names=["ui.example.com"]
    )

    leaf = _leaf(result)
    ca = x509.load_pem_x509_certificate(cacert.read_bytes())
    leaf.verify_directly_issued_by(ca)  # raises if it isn't
    assert ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca

    eku = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert ExtendedKeyUsageOID.SERVER_AUTH in eku

    # the first configured name wins the CN, and loopback is always covered
    assert result.common_name == "ui.example.com"
    assert leaf.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == (
        "ui.example.com"
    )
    san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert "ui.example.com" in san.get_values_for_type(x509.DNSName)
    assert "localhost" in san.get_values_for_type(x509.DNSName)
    assert {str(ip) for ip in san.get_values_for_type(x509.IPAddress)} == {
        "127.0.0.1",
        "::1",
    }


def test_common_name_falls_back_to_the_hostname(paths):
    cert, key, cacert = paths
    result = bootstrap_gateway_tls(hostname="gw.example.com")
    assert result.common_name == "gw.example.com"


def test_writes_locked_down_modes_and_leaves_no_ca_key(paths):
    cert, key, cacert = paths
    bootstrap_gateway_tls(hostname="gw.example.com")

    assert stat.S_IMODE(cert.stat().st_mode) == 0o644
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    assert stat.S_IMODE(cacert.stat().st_mode) == 0o644
    assert stat.S_IMODE(cert.parent.stat().st_mode) == 0o700
    # the CA key signs one leaf and is dropped — nothing else may land on disk
    assert sorted(p.name for p in cert.parent.iterdir()) == [
        "cacert.pem",
        "server.key",
        "server.pem",
    ]


def test_default_lifetime_stays_inside_the_browser_cap(paths):
    cert, key, cacert = paths
    now = datetime.datetime.now(datetime.UTC)

    result = bootstrap_gateway_tls(hostname="gw.example.com")
    assert result.not_after == _leaf(result).not_valid_after_utc
    assert (result.not_after - now).days == pytest.approx(GATEWAY_LEAF_DAYS, abs=1)
    # Safari and Chrome reject a browser-facing cert valid beyond 398 days, even
    # from a root the operator imported.
    assert (result.not_after - now).days < 398


def test_a_leaf_never_outlives_its_ca(paths):
    cert, key, cacert = paths
    result = bootstrap_gateway_tls(hostname="gw.example.com", days=40000)
    ca = x509.load_pem_x509_certificate(cacert.read_bytes())
    assert result.not_after == ca.not_valid_after_utc


def test_refuses_to_overwrite_without_force(paths):
    cert, key, cacert = paths
    bootstrap_gateway_tls(hostname="gw.example.com")
    before = cert.read_bytes()

    with pytest.raises(GatewayTlsError, match="--force"):
        bootstrap_gateway_tls(hostname="gw.example.com")
    assert cert.read_bytes() == before


def test_force_reissues_a_different_cert(paths):
    cert, key, cacert = paths
    first = _leaf(bootstrap_gateway_tls(hostname="gw.example.com"))
    second = _leaf(bootstrap_gateway_tls(hostname="gw.example.com", force=True))
    assert first.serial_number != second.serial_number
    # a new CA too, which is why the caller must tell the operator to re-trust it
    assert (
        second.verify_directly_issued_by(
            x509.load_pem_x509_certificate(cacert.read_bytes())
        )
        is None
    )
    with pytest.raises(Exception):
        first.verify_directly_issued_by(
            x509.load_pem_x509_certificate(cacert.read_bytes())
        )


def test_refuses_a_host_that_runs_the_apis_pki_even_with_force():
    """The dangerous case: on a co-located host the fixed tls paths ARE the API's
    shared cert. Replacing cacert.pem there swaps the CA the API verifies clients
    against, rejecting admin, metrics and every enrolled gateway at once."""
    api = bootstrap(hostname="api.example.com")
    before = {p: p.read_bytes() for p in (api.ca_cert, api.server_cert, api.server_key)}

    with pytest.raises(GatewayTlsError, match="backup API's PKI"):
        bootstrap_gateway_tls(hostname="gw.example.com", force=True)
    assert {p: p.read_bytes() for p in before} == before


def test_serve_gateway_accepts_the_generated_material():
    """The gate this whole feature exists to satisfy: serve_gateway exits 1 unless
    _require_tls_present can load all three files."""
    bootstrap_gateway_tls(hostname="gw.example.com")
    _require_tls_present()
