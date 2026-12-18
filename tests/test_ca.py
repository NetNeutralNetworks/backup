"""Unit tests for client-cert issuance (nc_backup.cli.ca)."""

from __future__ import annotations


import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from nc_backup.cli.ca import (
    CertIssueError,
    generate_ca,
    issue_client_cert,
)


def _verify_ecdsa(ca_pub, cert) -> None:
    """Verify an ECDSA-P256/SHA-256 signature on `cert` by the CA public key."""
    ca_pub.verify(cert.signature, cert.tbs_certificate_bytes, ec.ECDSA(hashes.SHA256()))


def _make_ca() -> tuple[bytes, bytes]:
    cert, key = generate_ca("test-CA", days=10)
    return cert.encode(), key.encode()


def test_issue_client_cert_is_signed_and_client_auth():
    ca_cert_pem, ca_key_pem = _make_ca()
    cert_pem, key_pem = issue_client_cert(ca_cert_pem, ca_key_pem, "dash", days=30)
    cert = x509.load_pem_x509_certificate(cert_pem.encode())
    ca_cert = x509.load_pem_x509_certificate(ca_cert_pem)

    assert cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == "dash"
    assert cert.issuer == ca_cert.subject
    # 30 days asked of a 10-day CA: no leaf outlives its CA.
    assert cert.not_valid_after_utc == ca_cert.not_valid_after_utc
    eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert ExtendedKeyUsageOID.CLIENT_AUTH in eku
    assert (
        cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is False
    )
    # Client certs are CN-only (no SANs).
    with pytest.raises(x509.ExtensionNotFound):
        cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)

    # Client key stays Ed25519; RFC 8410 forbids keyEncipherment on it.
    assert isinstance(cert.public_key(), ed25519.Ed25519PublicKey)
    ku = cert.extensions.get_extension_for_class(x509.KeyUsage).value
    assert ku.digital_signature is True
    assert ku.key_encipherment is False

    # The Ed25519 client cert is signed by the ECDSA CA.
    _verify_ecdsa(ca_cert.public_key(), cert)
    # The returned private key parses.
    serialization.load_pem_private_key(key_pem.encode(), password=None)


def test_issue_rejects_bad_input():
    ca_cert_pem, ca_key_pem = _make_ca()
    with pytest.raises(CertIssueError):
        issue_client_cert(ca_cert_pem, ca_key_pem, "", days=1)
    with pytest.raises(CertIssueError):
        issue_client_cert(ca_cert_pem, ca_key_pem, "x", days=0)
    with pytest.raises(CertIssueError):
        issue_client_cert(b"not-a-cert", b"not-a-key", "x")


def test_generate_ca_is_self_signed_ca():
    cert_pem, key_pem = generate_ca("my-ca", days=100)
    cert = x509.load_pem_x509_certificate(cert_pem.encode())
    assert cert.subject == cert.issuer  # self-signed
    bc = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
    assert bc.ca is True
    ku = cert.extensions.get_extension_for_class(x509.KeyUsage).value
    assert ku.key_cert_sign is True
    # ECDSA P-256 CA (browser-compatible), self-signed with SHA-256.
    assert isinstance(cert.public_key(), ec.EllipticCurvePublicKey)
    assert isinstance(cert.public_key().curve, ec.SECP256R1)
    _verify_ecdsa(cert.public_key(), cert)
    serialization.load_pem_private_key(key_pem.encode(), password=None)
