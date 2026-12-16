"""Run a command on a hypervisor: a plain execve when it is local, else over ssh
with the key and pinned known_hosts the libvirt transport uses."""

from __future__ import annotations

import shlex
from pathlib import Path

from ..config import Hypervisor
from . import hostkeys


def ssh_prefix(hv: Hypervisor, ssh_dir: Path | None) -> list[str] | None:
    """Argv prefix that runs a command on the hypervisor: [] when it is local, an
    ssh wrapper when remote, None when ssh can't be set up (no ssh dir or key)."""
    login = hostkeys.ssh_login(hv)
    if login is None:
        return []
    if ssh_dir is None:
        return None
    key = hostkeys.private_key(ssh_dir)
    if key is None:
        return None
    user, host, port = login
    return [
        "ssh",
        "-p",
        str(port),
        "-i",
        str(key),
        "-o",
        f"UserKnownHostsFile={ssh_dir / hostkeys.KNOWN_HOSTS_NAME}",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "BatchMode=yes",
        "--",  # stop option parsing: the destination is never read as a flag
        f"{user}@{host}" if user else host,
    ]


def command(prefix: list[str], argv: list[str]) -> list[str]:
    """`argv` as run through `prefix`. Over ssh the trailing words are joined by a
    remote *shell*, so they are quoted into one word; locally it is an execve."""
    return [*prefix, shlex.join(argv)] if prefix else list(argv)
