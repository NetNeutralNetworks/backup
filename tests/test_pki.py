"""First-boot PKI bootstrap tests (nc_backup.cli.pki)."""

from __future__ import annotations

import stat

from cryptography import x509
from cryptography.x509.oid import NameOID

from nc_backup.cli.pki import bootstrap, stage_management_bundle


def test_bootstrap_creates_pki_with_locked_down_keys(tmp_path):
    r = bootstrap(
        tmp_path / "tls",
        server_names=["nc.example"],
        hostname="thehost",
    )

    for f in (
        r.ca_cert,
        r.ca_key,
        r.server_cert,
        r.server_key,
        r.admin_cert,
        r.admin_key,
        r.ui_user_cert,
        r.ui_user_key,
        r.metrics_cert,
        r.metrics_key,
    ):
        assert f.is_file()
    # private keys are 0600, dir is 0700
    for key in (r.ca_key, r.server_key, r.admin_key, r.ui_user_key, r.metrics_key):
        assert stat.S_IMODE(key.stat().st_mode) == 0o600
    assert stat.S_IMODE(r.tls_dir.stat().st_mode) == 0o700

    ca = x509.load_pem_x509_certificate(r.ca_cert.read_bytes())

    def cn(path):
        cert = x509.load_pem_x509_certificate(path.read_bytes())
        assert cert.issuer == ca.subject  # signed by the CA
        return cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value

    # the three fixed client identities, with their fixed CNs
    assert cn(r.admin_cert) == "nc-backup-admin"
    assert cn(r.ui_user_cert) == "nc-backup-ui"
    assert cn(r.metrics_cert) == "nc-backup-metrics"

    # server cert carries the hostname + extra SAN
    server = x509.load_pem_x509_certificate(r.server_cert.read_bytes())
    sans = server.extensions.get_extension_for_class(
        x509.SubjectAlternativeName
    ).value.get_values_for_type(x509.DNSName)
    assert "thehost" in sans and "nc.example" in sans

    # a client cert is clientAuth (not serverAuth)
    ui = x509.load_pem_x509_certificate(r.ui_user_cert.read_bytes())
    eku = ui.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert x509.ExtendedKeyUsageOID.CLIENT_AUTH in eku
    assert x509.ExtendedKeyUsageOID.SERVER_AUTH not in eku


def test_bootstrap_is_idempotent(tmp_path):
    r1 = bootstrap(tmp_path / "tls")
    ca_before = r1.ca_cert.read_bytes()
    admin_before = r1.admin_cert.read_bytes()
    ui_before = r1.ui_user_cert.read_bytes()
    metrics_before = r1.metrics_cert.read_bytes()

    r2 = bootstrap(tmp_path / "tls")
    # existing material is not regenerated
    assert r2.ca_cert.read_bytes() == ca_before
    assert r2.admin_cert.read_bytes() == admin_before
    assert r2.ui_user_cert.read_bytes() == ui_before
    assert r2.metrics_cert.read_bytes() == metrics_before


def test_bootstrap_splits_server_tls_from_pki(tmp_path):
    """Server-facing material lands in tls_dir; the CA key + client bundles land
    in pki_dir."""
    tls_dir = tmp_path / "tls"
    pki_dir = tmp_path / "pki"
    r = bootstrap(tls_dir, pki_dir=pki_dir)

    # server-facing: ca.crt, server cert/key under tls_dir
    for f in (r.ca_cert, r.server_cert, r.server_key):
        assert f.parent == tls_dir and f.is_file()
    # private PKI: CA key + admin/ui/metrics bundles under pki_dir
    for f in (
        r.ca_key,
        r.admin_cert,
        r.admin_key,
        r.ui_user_cert,
        r.ui_user_key,
        r.metrics_cert,
        r.metrics_key,
    ):
        assert f.parent == pki_dir and f.is_file()


def test_stage_management_bundle_copies_only_ui_bundle(tmp_path):
    """Only the ui-user bundle + CA cert are staged; the admin cert and CA key
    never leave the private PKI."""
    pki = tmp_path / "pki"
    pki.mkdir()
    (pki / "ui-user.pem").write_text("UICERT")
    (pki / "ui-user.key").write_text("UIKEY")
    (pki / "admin.pem").write_text("ADMIN")  # must not be copied
    (pki / "cacert.key").write_text("CAKEY")  # must not be copied
    cacert = tmp_path / "tls" / "cacert.pem"
    cacert.parent.mkdir()
    cacert.write_text("CA")
    mtls = tmp_path / "management" / "mtls"

    assert stage_management_bundle(pki, cacert, mtls) is True
    assert (mtls / "ui-user.pem").read_text() == "UICERT"
    assert (mtls / "ui-user.key").read_text() == "UIKEY"
    assert (mtls / "cacert.pem").read_text() == "CA"
    assert not (mtls / "admin.pem").exists()
    assert not (mtls / "cacert.key").exists()
    assert stat.S_IMODE((mtls / "ui-user.key").stat().st_mode) == 0o600
    # The dir holds a private key → not world-traversable.
    assert stat.S_IMODE(mtls.stat().st_mode) == 0o700


def test_stage_management_bundle_skips_when_sources_absent(tmp_path):
    mtls = tmp_path / "mtls"
    assert (
        stage_management_bundle(tmp_path / "empty", tmp_path / "nope.pem", mtls)
        is False
    )
    assert not mtls.exists()
