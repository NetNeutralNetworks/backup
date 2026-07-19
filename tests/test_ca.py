"""Unit tests for client-cert issuance (nc_backup.cli.ca)."""

from __future__ import annotations

import datetime

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from nc_backup.cli.ca import (
    CertIssueError,
    generate_ca,
    issue_client_cert,
    issue_server_cert,
)


def _make_ca() -> tuple[bytes, bytes]:
    key = ed25519.Ed25519PrivateKey.generate()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test-CA")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=10))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, None)
    )
    return (
        cert.public_bytes(serialization.Encoding.PEM),
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )


def test_issue_client_cert_is_signed_and_client_auth():
    ca_cert_pem, ca_key_pem = _make_ca()
    cert_pem, key_pem = issue_client_cert(
        ca_cert_pem, ca_key_pem, "dash", sans=["a.example", "10.0.0.1"], days=30
    )
    cert = x509.load_pem_x509_certificate(cert_pem.encode())
    ca_cert = x509.load_pem_x509_certificate(ca_cert_pem)

    assert cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == "dash"
    assert cert.issuer == ca_cert.subject
    eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert ExtendedKeyUsageOID.CLIENT_AUTH in eku
    assert (
        cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is False
    )
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert "a.example" in san.get_values_for_type(x509.DNSName)

    # Ed25519 key; RFC 8410 forbids keyEncipherment on signature-only keys.
    assert isinstance(cert.public_key(), ed25519.Ed25519PublicKey)
    ku = cert.extensions.get_extension_for_class(x509.KeyUsage).value
    assert ku.digital_signature is True
    assert ku.key_encipherment is False

    # The signature verifies against the CA public key.
    ca_cert.public_key().verify(cert.signature, cert.tbs_certificate_bytes)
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
    assert isinstance(cert.public_key(), ed25519.Ed25519PublicKey)
    # self-signature verifies with its own public key
    cert.public_key().verify(cert.signature, cert.tbs_certificate_bytes)
    serialization.load_pem_private_key(key_pem.encode(), password=None)


def test_issue_server_cert_has_server_auth_and_sans():
    ca_cert_pem, ca_key_pem = _make_ca()
    cert_pem, _ = issue_server_cert(
        ca_cert_pem, ca_key_pem, "host.example", sans=["host.example", "127.0.0.1"]
    )
    cert = x509.load_pem_x509_certificate(cert_pem.encode())
    eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert ExtendedKeyUsageOID.SERVER_AUTH in eku
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert "host.example" in san.get_values_for_type(x509.DNSName)
    assert isinstance(cert.public_key(), ed25519.Ed25519PublicKey)
    x509.load_pem_x509_certificate(ca_cert_pem).public_key().verify(
        cert.signature, cert.tbs_certificate_bytes
    )
