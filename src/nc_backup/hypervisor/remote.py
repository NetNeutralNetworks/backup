"""Run a command on a hypervisor: a plain execve when it is local, else over ssh
with the managed key and known_hosts.

Short commands share one connection per host (ssh's ControlMaster): a session
on an open connection takes about 10 ms where a login takes 150 or more. The
connection closes after `_PERSIST` idle seconds. Its socket is in a directory
only the service reads, and no other ssh of the service uses that directory, so
a shared connection is always one checked against the managed known_hosts. A
host that refuses one more session (sshd's MaxSessions) gets a connection of
its own from ssh. A data stream is not shared: it takes a connection, and its
cipher thread, for itself. AES-GCM goes first: with AES instructions it costs
half the CPU of ssh's default ChaCha20-Poly1305, which stays as the fallback."""

from __future__ import annotations

import shlex
from pathlib import Path

from ..config import Hypervisor, state_dir
from . import hostkeys

_PERSIST = 60
# A Unix socket's path holds 107 characters: the directory, `/`, ssh's 40 for
# `%C` and the 17 it adds while it binds.
_MUX_ROOM = 107 - 58
_UNSHARED = ["-o", "ControlPath=none"]  # whatever an ssh config says
_CIPHERS = ["-o", "Ciphers=^aes256-gcm@openssh.com,aes128-gcm@openssh.com"]


def _shared() -> list[str]:
    """The options that share a connection: `_UNSHARED` when its directory
    can't be made or leaves no room for a socket's name."""
    mux = state_dir() / "ssh-mux"
    if len(str(mux)) > _MUX_ROOM or "%" in str(mux):
        return _UNSHARED
    try:
        mux.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        return _UNSHARED
    return [
        "-o",
        "ControlMaster=auto",
        "-o",
        f"ControlPath={mux}/%C",
        "-o",
        f"ControlPersist={_PERSIST}",
    ]


def ssh_prefix(
    hv: Hypervisor, ssh_dir: Path | None, *, shared: bool = True
) -> list[str] | None:
    """Argv prefix that runs a command on the hypervisor: [] when it is local, an
    ssh wrapper when remote, None when ssh can't be set up (no ssh dir or key).
    `shared=False` for a data stream."""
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
        *_CIPHERS,
        *(_shared() if shared else _UNSHARED),
        "--",  # stop option parsing: the destination is never read as a flag
        f"{user}@{host}" if user else host,
    ]


def command(prefix: list[str], argv: list[str]) -> list[str]:
    """`argv` as run through `prefix`. Over ssh the trailing words are joined by a
    remote *shell*, so they are quoted into one word; locally it is an execve."""
    return [*prefix, shlex.join(argv)] if prefix else list(argv)
