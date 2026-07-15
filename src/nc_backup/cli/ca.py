"""The service's small in-process CA.

Generates the CA itself (``generate_ca``), the server certificate
(``issue_server_cert``), and client certificates (``issue_client_cert``) — used
by ``nbctl pki init`` bootstrap and ``nbctl pki issue`` (see ``pki.py``). All
functions return PEM strings and never touch the filesystem.
"""

from __future__ import annotations

import datetime
import ipaddress

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


class CertIssueError(Exception):
    """The CA material is unusable or the request is invalid."""


def _san_entry(value: str) -> x509.GeneralName:
    """A SAN as an IPAddress if it parses as an IP, else a DNSName."""
    try:
        return x509.IPAddress(ipaddress.ip_address(value))
    except ValueError:
        return x509.DNSName(value)


def issue_client_cert(
    ca_cert_pem: bytes,
    ca_key_pem: bytes,
    cn: str,
    sans: list[str] | None = None,
    days: int = 365,
    now: datetime.datetime | None = None,
    key_size: int = 2048,
) -> tuple[str, str]:
    """Return (cert_pem, key_pem) for a new client cert signed by the CA.

    Raises CertIssueError if the CA material can't be loaded or `cn`/`days` are
    invalid.
    """
    if not cn:
        raise CertIssueError("a common name (cn) is required")
    if days < 1:
        raise CertIssueError("days must be >= 1")
    now = now or datetime.datetime.now(datetime.UTC)

    try:
        ca_cert = x509.load_pem_x509_certificate(ca_cert_pem)
        ca_key = serialization.load_pem_private_key(ca_key_pem, password=None)
    except (ValueError, TypeError) as exc:
        raise CertIssueError(f"could not load CA certificate/key: {exc}") from exc

    client_key = rsa.generate_private_key(public_exponent=65537, key_size=key_size)
    client_pub = client_key.public_key()
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])

    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca_cert.subject)
        .public_key(client_pub)
        .serial_number(x509.random_serial_number())
        # small backdate absorbs clock skew between issuer and verifier
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=days))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_encipherment=True,
                content_commitment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False
        )
        # SKI/AKI so strict verifiers (e.g. OpenSSL via Python ssl) accept the chain.
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(client_pub),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_cert.public_key()),
            critical=False,
        )
    )
    san_values = [s for s in (sans or []) if s]
    if san_values:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([_san_entry(s) for s in san_values]),
            critical=False,
        )

    cert = builder.sign(ca_key, hashes.SHA256())
    return _cert_pem(cert), _key_pem(client_key)


def _cert_pem(cert: x509.Certificate) -> str:
    return cert.public_bytes(serialization.Encoding.PEM).decode()


def _key_pem(key: rsa.RSAPrivateKey) -> str:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def generate_ca(cn: str = "nc-backup CA", days: int = 3650) -> tuple[str, str]:
    """Return (cert_pem, key_pem) for a fresh self-signed CA."""
    now = datetime.datetime.now(datetime.UTC)
    key = rsa.generate_private_key(public_exponent=65537, key_size=4096)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=days))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                key_cert_sign=True,
                crl_sign=True,
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    return _cert_pem(cert), _key_pem(key)


def issue_server_cert(
    ca_cert_pem: bytes,
    ca_key_pem: bytes,
    cn: str,
    sans: list[str] | None = None,
    days: int = 3650,
    key_size: int = 2048,
) -> tuple[str, str]:
    """Return (cert_pem, key_pem) for a server cert (serverAuth) signed by the CA."""
    if not cn:
        raise CertIssueError("a common name (cn) is required")
    now = datetime.datetime.now(datetime.UTC)
    try:
        ca_cert = x509.load_pem_x509_certificate(ca_cert_pem)
        ca_key = serialization.load_pem_private_key(ca_key_pem, password=None)
    except (ValueError, TypeError) as exc:
        raise CertIssueError(f"could not load CA certificate/key: {exc}") from exc

    server_key = rsa.generate_private_key(public_exponent=65537, key_size=key_size)
    server_pub = server_key.public_key()
    builder = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
        .issuer_name(ca_cert.subject)
        .public_key(server_pub)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=days))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(server_pub),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_cert.public_key()),
            critical=False,
        )
    )
    # De-dupe SANs, keep the CN covered.
    san_values: list[str] = []
    for value in [cn, *(sans or [])]:
        if value and value not in san_values:
            san_values.append(value)
    builder = builder.add_extension(
        x509.SubjectAlternativeName([_san_entry(s) for s in san_values]), critical=False
    )
    cert = builder.sign(ca_key, hashes.SHA256())
    return _cert_pem(cert), _key_pem(server_key)
