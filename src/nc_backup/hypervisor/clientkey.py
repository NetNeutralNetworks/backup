"""The SSH key nc-backup logs in to hypervisors with (`hostkeys.private_key`)."""

from __future__ import annotations

import os
from pathlib import Path

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from .hostkeys import fingerprint, private_key

KEY_NAME = "id_ed25519"
COMMENT = "nc-backup"


def ensure(ssh_dir: Path) -> Path | None:
    """Create `id_ed25519` and its `.pub` when `ssh_dir` holds no key.

    Returns the new key's path, or None when a key was already there. Never
    overwrites: the create fails if the file appears meanwhile.
    """
    if private_key(ssh_dir) is not None:
        return None
    ssh_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = ed25519.Ed25519PrivateKey.generate()
    path = ssh_dir / KEY_NAME
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.OpenSSH,
                serialization.NoEncryption(),
            )
        )
    path.with_name(KEY_NAME + ".pub").write_text(_openssh(key.public_key()) + "\n")
    return path


def public_key(ssh_dir: Path) -> tuple[str, str] | None:
    """(OpenSSH public key line, SHA256 fingerprint) of the key in use, else None.

    Derived from the private key, so a stale `.pub` beside it is never shown.
    Raises ValueError when the key cannot be read (encrypted or unknown format).
    """
    path = private_key(ssh_dir)
    if path is None:
        return None
    data = path.read_bytes()
    load = (
        serialization.load_ssh_private_key
        if data.startswith(b"-----BEGIN OPENSSH PRIVATE KEY-----")
        else serialization.load_pem_private_key
    )
    try:
        line = _openssh(load(data, password=None).public_key())
    except (ValueError, TypeError, UnsupportedAlgorithm) as exc:
        raise ValueError(f"cannot read {path.name}: {exc}") from None
    return line, fingerprint(line.split()[1])


def _openssh(pub) -> str:
    blob = pub.public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    ).decode()
    return f"{blob} {COMMENT}"
