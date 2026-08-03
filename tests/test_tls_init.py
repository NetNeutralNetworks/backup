"""The server certificate both listeners present (nbctl tls init)."""

from __future__ import annotations

import datetime
import stat
import threading

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from nc_backup import config
from nc_backup.cli.pki import TlsInitError, bootstrap, bootstrap_tls
from nc_backup.config import SERVER_LEAF_DAYS
from nc_backup.serve import _require_tls_present


@pytest.fixture
def paths():
    """The fixed tls paths under the ambient (per-test) root."""
    return config.server_cert(), config.server_key(), config.ca_cert()


def _leaf(result):
    return x509.load_pem_x509_certificate(result.cert.read_bytes())


def _spki(public_key):
    return public_key.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )


def test_issues_a_server_cert_from_its_own_ca(paths):
    cert, key, cacert = paths
    result = bootstrap_tls(hostname="gw.example.com", server_names=["ui.example.com"])

    assert result.created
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
    result = bootstrap_tls(hostname="gw.example.com")
    assert result.common_name == "gw.example.com"


def test_writes_locked_down_modes_and_leaves_no_ca_key(paths):
    cert, key, cacert = paths
    bootstrap_tls(hostname="gw.example.com")

    assert stat.S_IMODE(cert.stat().st_mode) == 0o644
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    assert stat.S_IMODE(cacert.stat().st_mode) == 0o644
    assert stat.S_IMODE(cert.parent.stat().st_mode) == 0o700
    # the CA key signs one leaf and is dropped — nothing else may land on disk
    # (this also proves the init lock file was removed)
    assert sorted(p.name for p in cert.parent.iterdir()) == [
        "cacert.pem",
        "server.key",
        "server.pem",
    ]


def test_default_lifetime_matches_the_ca(paths):
    """10 years by default: the CA key is discarded, so a shorter leaf could
    never be renewed — only replaced with a whole new CA."""
    cert, key, cacert = paths
    now = datetime.datetime.now(datetime.UTC)

    result = bootstrap_tls(hostname="gw.example.com")
    assert result.not_after == _leaf(result).not_valid_after_utc
    assert (result.not_after - now).days == pytest.approx(SERVER_LEAF_DAYS, abs=1)
    # the clamp puts it exactly at the CA's own expiry
    ca = x509.load_pem_x509_certificate(cacert.read_bytes())
    assert result.not_after == ca.not_valid_after_utc


def test_days_can_opt_into_the_browser_cap(paths):
    """Safari and Chrome reject a server cert valid beyond 398 days, even from a
    root the operator imported — so a directly browser-facing gateway asks for
    a shorter one."""
    cert, key, cacert = paths
    now = datetime.datetime.now(datetime.UTC)

    result = bootstrap_tls(hostname="gw.example.com", days=397)
    assert (result.not_after - now).days < 398


def test_a_leaf_never_outlives_its_ca(paths):
    cert, key, cacert = paths
    result = bootstrap_tls(hostname="gw.example.com", days=40000)
    ca = x509.load_pem_x509_certificate(cacert.read_bytes())
    assert result.not_after == ca.not_valid_after_utc


def test_second_run_is_an_idempotent_noop(paths):
    cert, key, cacert = paths
    first = bootstrap_tls(hostname="gw.example.com", server_names=["ui.example.com"])
    before = cert.read_bytes()

    second = bootstrap_tls(hostname="other.example.com")
    assert not second.created
    assert cert.read_bytes() == before
    # the result describes the cert on disk, not the arguments
    assert second.common_name == first.common_name
    assert set(second.sans) == set(first.sans)
    assert second.not_after == first.not_after


def test_partial_material_is_refused(paths):
    cert, key, cacert = paths
    bootstrap_tls(hostname="gw.example.com")
    before = cert.read_bytes()
    key.unlink()

    with pytest.raises(TlsInitError, match="incomplete"):
        bootstrap_tls(hostname="gw.example.com")
    assert cert.read_bytes() == before  # the survivors were not touched


def test_force_reissues_a_different_cert(paths):
    cert, key, cacert = paths
    first = _leaf(bootstrap_tls(hostname="gw.example.com"))
    second = _leaf(bootstrap_tls(hostname="gw.example.com", force=True))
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


def test_coexists_with_the_client_pki(paths):
    """tls init and pki init are independent: minting the server cert on a host
    that runs the API's client PKI must neither fail nor touch that PKI."""
    cert, key, cacert = paths
    r = bootstrap()
    pki_before = {p: p.read_bytes() for p in (r.ca_cert, r.admin_cert)}

    result = bootstrap_tls(hostname="api.example.com")

    assert result.created and cert.is_file()
    assert {p: p.read_bytes() for p in pki_before} == pki_before
    # distinct anchors: the server cert does not chain to the client CA
    client_ca = x509.load_pem_x509_certificate(r.ca_cert.read_bytes())
    with pytest.raises(Exception):
        _leaf(result).verify_directly_issued_by(client_ca)


def test_concurrent_inits_yield_one_matching_set(paths):
    """Containers sharing the tls volume race on first boot; the lock must
    leave exactly one coherent cert/key/CA set."""
    cert, key, cacert = paths
    results, errors = [], []

    def run():
        try:
            results.append(bootstrap_tls(hostname="race.example.com"))
        except Exception as exc:  # noqa: BLE001 — collected for the assertion
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert sum(r.created for r in results) == 1
    # one coherent set: the key on disk belongs to the cert on disk
    leaf = x509.load_pem_x509_certificate(cert.read_bytes())
    private = serialization.load_pem_private_key(key.read_bytes(), password=None)
    assert _spki(leaf.public_key()) == _spki(private.public_key())
    leaf.verify_directly_issued_by(x509.load_pem_x509_certificate(cacert.read_bytes()))
    assert not (cert.parent / ".tls-init.lock").exists()


def test_serve_gateway_accepts_the_generated_material():
    """serve_gateway exits 1 unless _require_tls_present can load all three."""
    bootstrap_tls(hostname="gw.example.com")
    _require_tls_present()


def test_serve_api_additionally_requires_the_client_ca():
    """The API listener is mandatory-mTLS: without the client CA nothing could
    ever connect, so it must refuse to start."""
    bootstrap_tls(hostname="api.example.com")
    with pytest.raises(SystemExit):
        _require_tls_present(mtls=True)
    bootstrap()
    _require_tls_present(mtls=True)
