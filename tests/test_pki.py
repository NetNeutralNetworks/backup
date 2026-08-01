"""First-boot PKI bootstrap tests (nc_backup.cli.pki)."""

from __future__ import annotations

import stat

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.x509.oid import NameOID

import pytest

from nc_backup.cli.pki import PkiIncompleteError, bootstrap, stage_gateway_bundle


def test_bootstrap_creates_pki_with_locked_down_keys(tmp_path):
    r = bootstrap(
        tmp_path / "tls",
        server_names=["nc.example"],
        hostname="thehost",
    )

    for f in (
        r.ca_cert,
        r.server_cert,
        r.server_key,
        r.admin_cert,
        r.admin_key,
        r.gateway_cert,
        r.gateway_key,
        r.metrics_cert,
        r.metrics_key,
    ):
        assert f.is_file()
    # private keys are 0600, dir is 0700
    for key in (r.server_key, r.admin_key, r.gateway_key, r.metrics_key):
        assert stat.S_IMODE(key.stat().st_mode) == 0o600
    assert stat.S_IMODE(r.tls_dir.stat().st_mode) == 0o700

    ca = x509.load_pem_x509_certificate(r.ca_cert.read_bytes())

    def cn(path):
        cert = x509.load_pem_x509_certificate(path.read_bytes())
        assert cert.issuer == ca.subject  # signed by the CA
        return cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value

    # the three fixed client identities, with their fixed CNs
    assert cn(r.admin_cert) == "nc-backup-admin"
    assert cn(r.gateway_cert) == "nc-backup-gateway"
    assert cn(r.metrics_cert) == "nc-backup-metrics"

    # server cert carries the hostname + extra SAN
    server = x509.load_pem_x509_certificate(r.server_cert.read_bytes())
    sans = server.extensions.get_extension_for_class(
        x509.SubjectAlternativeName
    ).value.get_values_for_type(x509.DNSName)
    assert "thehost" in sans and "nc.example" in sans

    # a client cert is clientAuth (not serverAuth)
    ui = x509.load_pem_x509_certificate(r.gateway_cert.read_bytes())
    eku = ui.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert x509.ExtendedKeyUsageOID.CLIENT_AUTH in eku
    assert x509.ExtendedKeyUsageOID.SERVER_AUTH not in eku


def test_bootstrap_never_writes_the_ca_key(tmp_path):
    """The issuance key is the one thing that could mint a new admin cert."""
    r = bootstrap(tmp_path / "tls")

    assert not (r.pki_dir / "cacert.key").exists()
    # ...nor under any other name: no file on disk is a private key the CA cert's
    # public key belongs to.
    ca_pub = x509.load_pem_x509_certificate(r.pki_ca_cert.read_bytes()).public_key()
    ca_spki = ca_pub.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    for f in [*r.pki_dir.iterdir(), *r.tls_dir.iterdir()]:
        try:
            key = serialization.load_pem_private_key(f.read_bytes(), password=None)
        except (ValueError, TypeError):
            continue
        spki = key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        assert spki != ca_spki, f"{f} is the CA private key"


def test_no_leaf_outlives_the_ca(tmp_path):
    """Nothing can be reissued once the CA lapses, so a longer leaf is a lie."""
    r = bootstrap(tmp_path / "tls")
    ca_cert = x509.load_pem_x509_certificate(r.pki_ca_cert.read_bytes())

    for leaf in (r.server_cert, r.admin_cert, r.gateway_cert, r.metrics_cert):
        cert = x509.load_pem_x509_certificate(leaf.read_bytes())
        assert cert.not_valid_after_utc <= ca_cert.not_valid_after_utc


def test_bootstrap_refuses_a_partial_pki(tmp_path):
    """Half a PKI can't be repaired without the discarded key — fail, don't guess."""
    r = bootstrap(tmp_path / "tls")
    ca_before = r.pki_ca_cert.read_bytes()
    r.gateway_cert.unlink()

    with pytest.raises(PkiIncompleteError, match="incomplete"):
        bootstrap(tmp_path / "tls")
    # crucially, the surviving CA was not silently replaced
    assert r.pki_ca_cert.read_bytes() == ca_before


def test_bootstrap_refuses_when_only_the_server_cert_is_gone(tmp_path):
    r = bootstrap(tmp_path / "tls")
    r.server_cert.unlink()

    with pytest.raises(PkiIncompleteError, match="server.pem"):
        bootstrap(tmp_path / "tls")


def test_bootstrap_leaves_operator_supplied_server_tls_alone(tmp_path):
    """A cert the operator manages chains to their CA; it is not ours to replace."""
    tls_dir = tmp_path / "tls"
    tls_dir.mkdir(parents=True)
    (tls_dir / "server.pem").write_text("OPERATOR CERT")
    (tls_dir / "server.key").write_text("OPERATOR KEY")

    r = bootstrap(tls_dir, pki_dir=tmp_path / "pki")

    assert r.server_cert.read_text() == "OPERATOR CERT"
    assert r.server_key.read_text() == "OPERATOR KEY"
    assert r.admin_cert.is_file() and r.pki_ca_cert.is_file()


def test_bootstrap_is_idempotent(tmp_path):
    r1 = bootstrap(tmp_path / "tls")
    ca_before = r1.ca_cert.read_bytes()
    admin_before = r1.admin_cert.read_bytes()
    gateway_before = r1.gateway_cert.read_bytes()
    metrics_before = r1.metrics_cert.read_bytes()

    r2 = bootstrap(tmp_path / "tls")
    # existing material is not regenerated
    assert r2.ca_cert.read_bytes() == ca_before
    assert r2.admin_cert.read_bytes() == admin_before
    assert r2.gateway_cert.read_bytes() == gateway_before
    assert r2.metrics_cert.read_bytes() == metrics_before


def test_bootstrap_splits_server_tls_from_pki(tmp_path):
    """Server-facing material lands in tls_dir; the client bundles land in pki_dir."""
    tls_dir = tmp_path / "tls"
    pki_dir = tmp_path / "pki"
    r = bootstrap(tls_dir, pki_dir=pki_dir)

    # server-facing: ca.crt, server cert/key under tls_dir
    for f in (r.ca_cert, r.server_cert, r.server_key):
        assert f.parent == tls_dir and f.is_file()
    # private PKI: CA cert + admin/ui/metrics bundles under pki_dir
    for f in (
        r.pki_ca_cert,
        r.admin_cert,
        r.admin_key,
        r.gateway_cert,
        r.gateway_key,
        r.metrics_cert,
        r.metrics_key,
    ):
        assert f.parent == pki_dir and f.is_file()


def test_stage_gateway_bundle_copies_only_ui_bundle(tmp_path):
    """Only the gateway bundle + CA cert are staged; the admin cert and CA key
    never leave the private PKI."""
    pki = tmp_path / "pki"
    pki.mkdir()
    (pki / "gateway.pem").write_text("UICERT")
    (pki / "gateway.key").write_text("UIKEY")
    (pki / "admin.pem").write_text("ADMIN")  # must not be copied
    (pki / "cacert.key").write_text("CAKEY")  # must not be copied
    cacert = tmp_path / "tls" / "cacert.pem"
    cacert.parent.mkdir()
    cacert.write_text("CA")
    mtls = tmp_path / "gateway" / "mtls"

    assert stage_gateway_bundle(pki, cacert, mtls) is True
    assert (mtls / "gateway.pem").read_text() == "UICERT"
    assert (mtls / "gateway.key").read_text() == "UIKEY"
    assert (mtls / "cacert.pem").read_text() == "CA"
    assert not (mtls / "admin.pem").exists()
    assert not (mtls / "cacert.key").exists()
    assert stat.S_IMODE((mtls / "gateway.key").stat().st_mode) == 0o600
    # The dir holds a private key → not world-traversable.
    assert stat.S_IMODE(mtls.stat().st_mode) == 0o700


def test_stage_gateway_bundle_skips_when_sources_absent(tmp_path):
    mtls = tmp_path / "mtls"
    assert (
        stage_gateway_bundle(tmp_path / "empty", tmp_path / "nope.pem", mtls) is False
    )
    assert not mtls.exists()
