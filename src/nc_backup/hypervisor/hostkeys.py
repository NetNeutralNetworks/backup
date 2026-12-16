"""SSH host-key trust for hypervisor connections: scan → review → confirm.

This module owns ``{qemu_ssh_dir()}/known_hosts`` end to end:

* ``scan`` classifies each key ``ssh-keyscan`` offers as trusted, **new**, or
  **changed** (same host + type, different key — a possible MITM). New and
  changed keys are **never trusted automatically**; they land in a pending store
  (``known_hosts.pending.json``) with OpenSSH-style ``SHA256:`` fingerprints.
* ``confirm`` / ``reject`` resolve pending entries. Only ``confirm`` writes to
  known_hosts; confirming a *changed* key also removes the key it replaces.
* ``augment_uri`` adds ``known_hosts=`` (read only by libvirt's libssh
  transports; the ``ssh`` one uses ``~/.ssh/known_hosts``) and ``keyfile=`` to
  every ``*+ssh`` URI, and strips ``no_verify``.

``ssh-keyscan`` runs through the same injectable-runner seam as `discovery`, so
tests never spawn processes. A module lock + atomic writes serialize the
read-modify-writes within the single API process.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import shlex
import subprocess
import threading
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from ..config import Hypervisor, _atomic_write
from ..util import Runner, make_runner, probe_map

logger = logging.getLogger(__name__)


KNOWN_HOSTS_NAME = "known_hosts"
PENDING_NAME = "known_hosts.pending.json"

# Standard private-key filenames, in the order ssh itself prefers them.
_PRIVATE_KEY_NAMES = ("id_ed25519", "id_ecdsa", "id_rsa")


def private_key(ssh_dir: Path) -> Path | None:
    """The first standard private key present in `ssh_dir`, else None.

    The single source of truth for "which key do we authenticate ssh with":
    used both to pin `keyfile=` on libvirt URIs (`augment_uri`) and to pass
    `--ssh-private-key` to virtnbdbackup/virtnbdrestore, whose own SSH session
    (paramiko) ignores the URI's `keyfile=` and needs the key told to it
    explicitly.
    """
    for name in _PRIVATE_KEY_NAMES:
        key = ssh_dir / name
        if key.exists():
            return key
    return None


# Per-connection timeout ssh-keyscan applies itself (`-T`); the subprocess
# timeout (runner.discovery_timeout) bounds the whole probe on top.
_KEYSCAN_CONNECT_TIMEOUT = 5
# Serializes pending/known_hosts read-modify-writes (scan vs confirm/reject).
_LOCK = threading.Lock()


@dataclass
class HostKey:
    host: str  # known_hosts host field: "hv1.example" or "[hv1.example]:2222"
    key_type: str  # ssh-ed25519 | ecdsa-sha2-nistp256 | ssh-rsa | ...
    key: str  # base64 key blob
    fingerprint: str  # OpenSSH-style "SHA256:..." of the key blob


@dataclass
class PendingEntry(HostKey):
    hypervisor: str  # hypervisor name the key was scanned for
    scanned_at: str  # ISO timestamp of the scan
    status: str  # "new" | "changed" (changed = possible MITM)
    old_fingerprint: str | None = None  # the trusted key this would replace


@dataclass
class ScanResult:
    hypervisor: str
    host: str  # known_hosts host field probed ("" when not an ssh URI)
    trusted: list[HostKey]
    pending: list[PendingEntry]
    error: str | None = None  # unreachable / timeout / not an ssh URI


def fingerprint(key_b64: str) -> str:
    """OpenSSH-style SHA256 fingerprint of a base64 key blob (no padding)."""
    digest = hashlib.sha256(base64.b64decode(key_b64)).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def ssh_target(hv: Hypervisor) -> tuple[str, int] | None:
    """(host, port) the hypervisor's URI connects to over ssh, else None."""
    parts = urlsplit(hv.uri.format(fqdn=hv.fqdn or ""))
    if not parts.scheme.endswith("+ssh") or not parts.hostname:
        return None
    return parts.hostname, parts.port or 22


def ssh_login(hv: Hypervisor) -> tuple[str | None, str, int] | None:
    """(user, host, port) for running a command on the hypervisor over ssh, else
    None (local). Unlike `ssh_target` this covers `+tls` hosts: their URI port
    is libvirt's, so ssh uses 22. The host is the hypervisor's `nbd_ip` when it
    has one: backup data then takes the same network for every engine."""
    parts = urlsplit(hv.uri.format(fqdn=hv.fqdn or ""))
    if not parts.hostname or not parts.scheme.endswith(("+ssh", "+tls")):
        return None
    port = (parts.port or 22) if parts.scheme.endswith("+ssh") else 22
    return parts.username, str(hv.nbd_ip or parts.hostname), port


def ssh_hosts(hv: Hypervisor) -> list[tuple[str, int]]:
    """Every (host, port) the hypervisor is reached on over ssh: libvirt's
    (`ssh_target`) and the one commands run on (`ssh_login`)."""
    login = ssh_login(hv)
    hosts = [t for t in (ssh_target(hv), login and login[1:]) if t]
    return list(dict.fromkeys(hosts))


def known_hosts_host(host: str, port: int) -> str:
    """The host field OpenSSH uses in known_hosts: bare, or [host]:port."""
    return host if port == 22 else f"[{host}]:{port}"


# ---- known_hosts parsing ----------------------------------------------------


def _host_matches(pattern: str, host: str) -> bool:
    """Does a known_hosts host field (comma-separated, possibly hashed) cover
    `host`? `@`-marker and negated tokens never match (kept conservative)."""
    for token in pattern.split(","):
        if token.startswith("!"):
            continue
        if token.startswith("|1|"):
            try:
                _, _, salt, digest = token.split("|")
                mac = hmac.new(
                    base64.b64decode(salt), host.encode(), hashlib.sha1
                ).digest()
                if hmac.compare_digest(mac, base64.b64decode(digest)):
                    return True
            except ValueError, binascii.Error:
                continue
        elif token == host:
            return True
    return False


def _parse_known_hosts(path: Path) -> list[tuple[str, str, str]]:
    """(host_field, key_type, key_b64) triples; comments/markers skipped."""
    if not path.exists():
        return []
    entries: list[tuple[str, str, str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("@"):
            continue  # @cert-authority / @revoked: not plain keys, leave alone
        fields = line.split()
        if len(fields) < 3:
            continue
        entries.append((fields[0], fields[1], fields[2]))
    return entries


def list_trusted(ssh_dir: Path) -> list[HostKey]:
    """Keys currently trusted by known_hosts (hashed hosts shown opaquely)."""
    keys = []
    for host_field, key_type, key in _parse_known_hosts(ssh_dir / KNOWN_HOSTS_NAME):
        host = "(hashed)" if host_field.startswith("|1|") else host_field
        keys.append(HostKey(host, key_type, key, fingerprint(key)))
    return keys


def is_trusted(hv: Hypervisor, ssh_dir: Path) -> bool:
    """Whether the hypervisor's SSH host key is already in known_hosts.

    Non-ssh URIs (local `qemu:///`, `qemu+tls`) have no host-key gate → True.
    Used to skip unsolicited SSH connections to hosts not yet trusted.
    """
    target = ssh_target(hv)
    return target is None or _known(known_hosts_host(*target), ssh_dir)


def untrusted_login(hv: Hypervisor, ssh_dir: Path) -> str | None:
    """The known_hosts host of a hypervisor that commands reach over ssh (`+tls`
    hosts too) while its host key is not trusted; None when ssh would accept it
    or isn't used."""
    login = ssh_login(hv)
    if login is None:
        return None
    field = known_hosts_host(login[1], login[2])
    return None if _known(field, ssh_dir) else field


def _known(field: str, ssh_dir: Path) -> bool:
    return any(
        _host_matches(host_field, field)
        for host_field, _kt, _key in _parse_known_hosts(ssh_dir / KNOWN_HOSTS_NAME)
    )


# ---- pending store ----------------------------------------------------------


def list_pending(ssh_dir: Path) -> list[PendingEntry]:
    path = ssh_dir / PENDING_NAME
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return [PendingEntry(**entry) for entry in data]
    except (ValueError, TypeError) as exc:
        logger.warning("hostkeys: unreadable pending store %s: %s", path, exc)
        return []


def _save_pending(ssh_dir: Path, entries: list[PendingEntry]) -> None:
    ssh_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = ssh_dir / PENDING_NAME
    _atomic_write(path, json.dumps([asdict(e) for e in entries], indent=2) + "\n")
    path.chmod(0o600)


# ---- scanning ---------------------------------------------------------------


def _keyscan(
    host: str,
    port: int,
    keyscan_command: str,
    runner: Runner,
) -> list[tuple[str, str]]:
    """(key_type, key_b64) pairs ssh-keyscan collected; raises RuntimeError."""
    argv = shlex.split(keyscan_command) + ["-T", str(_KEYSCAN_CONNECT_TIMEOUT)]
    if port != 22:
        argv += ["-p", str(port)]
    argv.append(host)
    result = runner(argv)
    keys: list[tuple[str, str]] = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        fields = line.split()
        if len(fields) >= 3:
            keys.append((fields[1], fields[2]))
    if not keys:
        reason = result.stderr.strip() or "no keys returned"
        raise RuntimeError(f"ssh-keyscan found no keys for {host}: {reason}")
    return keys


def scan(
    hypervisors: Sequence[Hypervisor],
    ssh_dir: Path,
    *,
    keyscan_command: str = "ssh-keyscan",
    runner: Runner | None = None,
    timeout: float | None = None,
    now: str = "",
) -> list[ScanResult]:
    """Probe hypervisors' host keys and stage unknown ones for review.

    Never writes known_hosts: new/changed keys go to the pending store (deduped
    by host + key type, newest scan wins; entries that have since been trusted
    are dropped). An unreachable host yields a ScanResult with `error` instead
    of failing the sweep. `now` is an injectable ISO timestamp for the entries.
    """
    run = runner if runner is not None else make_runner(timeout)
    # Parse once, not per hypervisor: probe runs concurrently and known_hosts is
    # stable during the sweep (writes happen after, under _LOCK).
    parsed_known = _parse_known_hosts(ssh_dir / KNOWN_HOSTS_NAME)

    def probe(item: tuple[Hypervisor, str, int] | Hypervisor) -> ScanResult:
        if isinstance(item, Hypervisor):
            return ScanResult(item.name, "", [], [], error="not an ssh URI")
        hv, host, port = item
        kh_host = known_hosts_host(host, port)
        try:
            scanned = _keyscan(host, port, keyscan_command, run)
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            logger.warning(
                "hostkeys: keyscan of '%s' (%s) failed: %s", hv.name, kh_host, exc
            )
            return ScanResult(hv.name, kh_host, [], [], error=str(exc))
        return _classify(hv.name, kh_host, scanned, now)

    def _classify(
        hv_name: str, kh_host: str, scanned: list[tuple[str, str]], scanned_at: str
    ) -> ScanResult:
        known = [
            (key_type, key)
            for host_field, key_type, key in parsed_known
            if _host_matches(host_field, kh_host)
        ]
        result = ScanResult(hv_name, kh_host, [], [])
        for key_type, key in scanned:
            hk = HostKey(kh_host, key_type, key, fingerprint(key))
            if (key_type, key) in known:
                result.trusted.append(hk)
                continue
            old = next((k for t, k in known if t == key_type), None)
            old_fp = fingerprint(old) if old is not None else None
            if old is not None:
                logger.warning(
                    "hostkeys: key CHANGED for %s (%s): trusted %s, offered %s — possible MITM",
                    kh_host,
                    key_type,
                    old_fp,
                    hk.fingerprint,
                )
            result.pending.append(
                PendingEntry(
                    **asdict(hk),
                    hypervisor=hv_name,
                    scanned_at=scanned_at,
                    status="new" if old is None else "changed",
                    old_fingerprint=old_fp,
                )
            )
        return result

    # Every ssh host of each hypervisor (see `ssh_hosts`): a `+tls` host and an
    # `nbd_ip` are reached over ssh too, so their keys must be confirmable.
    items: list[tuple[Hypervisor, str, int] | Hypervisor] = []
    for hv in hypervisors:
        items += [(hv, host, port) for host, port in ssh_hosts(hv)] or [hv]
    results = probe_map(items, probe)

    with _LOCK:
        _merge_pending(ssh_dir, [p for r in results for p in r.pending])
    return results


def _merge_pending(ssh_dir: Path, fresh: list[PendingEntry]) -> None:
    """Fold newly scanned entries into the store (by host + key type, newest
    wins) and drop entries that known_hosts has since come to trust.

    Matches against the raw known_hosts lines (via `_host_matches`) so an entry
    trusted through a *hashed* host line is pruned too — `list_trusted` renders
    hashed hosts opaquely, which would never match a pending entry's real host.
    """
    known = _parse_known_hosts(ssh_dir / KNOWN_HOSTS_NAME)

    def is_trusted(e: PendingEntry) -> bool:
        return any(
            kt == e.key_type and key == e.key and _host_matches(host_field, e.host)
            for host_field, kt, key in known
        )

    merged = {(e.host, e.key_type): e for e in list_pending(ssh_dir)}
    for entry in fresh:
        merged[(entry.host, entry.key_type)] = entry
    kept = [e for e in merged.values() if not is_trusted(e)]
    if kept or (ssh_dir / PENDING_NAME).exists():
        _save_pending(ssh_dir, kept)


# ---- confirm / reject -------------------------------------------------------


def _select(
    entries: list[PendingEntry],
    fingerprints: Sequence[str] | None,
    host: str | None,
    select_all: bool,
) -> list[PendingEntry]:
    if select_all:
        return list(entries)
    if host is not None:
        return [
            e
            for e in entries
            if e.host == host
            or e.host == f"[{host}]"
            or e.host.startswith(f"[{host}]:")
        ]
    wanted = set(fingerprints or ())
    selected = [e for e in entries if e.fingerprint in wanted]
    missing = wanted - {e.fingerprint for e in selected}
    if missing:
        raise ValueError(f"not pending: {', '.join(sorted(missing))}")
    return selected


def confirm(
    ssh_dir: Path,
    *,
    fingerprints: Sequence[str] | None = None,
    host: str | None = None,
    select_all: bool = False,
) -> list[PendingEntry]:
    """Trust the selected pending keys: append them to known_hosts (replacing
    the stale key of any `changed` entry) and drop them from the pending store.
    Raises ValueError when a requested fingerprint isn't pending."""
    with _LOCK:
        entries = list_pending(ssh_dir)
        selected = _select(entries, fingerprints, host, select_all)
        if not selected:
            return []
        _write_known_hosts(ssh_dir, selected)
        remaining = [e for e in entries if e not in selected]
        _save_pending(ssh_dir, remaining)
    for e in selected:
        logger.info(
            "hostkeys: trusted %s %s %s%s",
            e.host,
            e.key_type,
            e.fingerprint,
            f" (replaced {e.old_fingerprint})" if e.status == "changed" else "",
        )
    return selected


def reject(
    ssh_dir: Path,
    *,
    fingerprints: Sequence[str] | None = None,
    host: str | None = None,
    select_all: bool = False,
) -> list[PendingEntry]:
    """Drop the selected pending keys without trusting them."""
    with _LOCK:
        entries = list_pending(ssh_dir)
        selected = _select(entries, fingerprints, host, select_all)
        if selected:
            _save_pending(ssh_dir, [e for e in entries if e not in selected])
    for e in selected:
        logger.info("hostkeys: rejected %s %s %s", e.host, e.key_type, e.fingerprint)
    return selected


def _write_known_hosts(ssh_dir: Path, confirmed: list[PendingEntry]) -> None:
    """Append confirmed keys; a `changed` key's stale line is removed first.

    Removal is surgical: a multi-host line only loses the matching host token,
    never the other hosts' trust. Rewritten atomically, modes 0700/0600.
    """
    ssh_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = ssh_dir / KNOWN_HOSTS_NAME
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    replaced = {(e.host, e.key_type) for e in confirmed if e.status == "changed"}
    kept: list[str] = []
    for line in lines:
        fields = line.split()
        if len(fields) >= 3 and not line.lstrip().startswith(("#", "@")):
            host_field, key_type = fields[0], fields[1]
            tokens = host_field.split(",")
            hosts = [
                h
                for h in tokens
                if not any(
                    t == key_type and _host_matches(h, host) for host, t in replaced
                )
            ]
            if not hosts:
                continue  # every host on this line is superseded
            if len(hosts) != len(tokens):
                fields[0] = ",".join(hosts)
                line = " ".join(fields)
        kept.append(line)
    kept.extend(f"{e.host} {e.key_type} {e.key}" for e in confirmed)
    _atomic_write(path, "\n".join(kept) + "\n")
    path.chmod(0o600)


# ---- URI wiring -------------------------------------------------------------


def augment_uri(uri: str, ssh_dir: Path | None) -> str:
    """Add `known_hosts=` (and `keyfile=` when a private key exists in ssh_dir)
    to `*+ssh` URIs, preserving any other query params already present. libvirt's
    `ssh` transport ignores `known_hosts=`; its libssh transports read it. A
    caller-supplied `no_verify` is stripped, never honored. Non-ssh URIs pass
    through untouched.
    """
    if ssh_dir is None:
        return uri
    parts = urlsplit(uri)
    if not parts.scheme.endswith("+ssh"):
        return uri
    params = dict(parse_qsl(parts.query, keep_blank_values=True))
    # Drop any no_verify: letting a caller disable host-key checking would
    # defeat the known_hosts trust store (fail closed).
    changed = params.pop("no_verify", None) is not None
    if "known_hosts" not in params:
        params["known_hosts"] = str(ssh_dir / KNOWN_HOSTS_NAME)
        changed = True
    if "keyfile" not in params:
        keyfile = private_key(ssh_dir)
        if keyfile is not None:
            params["keyfile"] = str(keyfile)
            changed = True
    if not changed:
        return uri
    # safe="/" keeps paths readable in logs; libvirt unescapes the rest.
    query = urlencode(params, safe="/", quote_via=quote)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))
