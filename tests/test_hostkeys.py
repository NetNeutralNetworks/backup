"""hostkeys: keyscan classification, pending store, confirm/reject, URI pinning."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import subprocess

import pytest

from nc_backup.config import Hypervisor
from nc_backup.hypervisor.hostkeys import (
    augment_uri,
    confirm,
    fingerprint,
    known_hosts_host,
    list_pending,
    list_trusted,
    reject,
    scan,
    ssh_hosts,
    ssh_login,
    ssh_target,
    untrusted_login,
)

KEY_A = base64.b64encode(b"key-material-a").decode()
KEY_B = base64.b64encode(b"key-material-b").decode()
KEY_C = base64.b64encode(b"key-material-c").decode()


def _hv(
    name="h1", fqdn="h1.example.com", uri="qemu+ssh://root@{fqdn}/system", nbd_ip=None
):
    return Hypervisor(name=name, fqdn=fqdn, uri=uri, nbd_ip=nbd_ip)


def _keyscan_runner(keys_by_host, stderr=""):
    """Fake ssh-keyscan: `keys_by_host` maps the host argv -> [(type, key)]."""

    def run(argv):
        host = argv[-1]
        lines = [f"{host} {t} {k}" for t, k in keys_by_host.get(host, [])]
        return subprocess.CompletedProcess(
            argv,
            0 if lines else 1,
            stdout="".join(f"{line}\n" for line in lines),
            stderr=stderr,
        )

    return run


def _known_hosts(ssh_dir):
    return (ssh_dir / "known_hosts").read_text()


# ---- fingerprints / targets / known_hosts host field ------------------------


def test_fingerprint_matches_openssh_format():
    # sha256(b"test") base64, unpadded — matches `ssh-keygen -lf` output shape.
    assert fingerprint(base64.b64encode(b"test").decode()) == (
        "SHA256:"
        + base64.b64encode(hashlib.sha256(b"test").digest()).decode().rstrip("=")
    )
    assert not fingerprint(KEY_A).endswith("=")


def test_ssh_target_variants():
    assert ssh_target(_hv()) == ("h1.example.com", 22)
    assert ssh_target(_hv(uri="qemu+ssh://root@{fqdn}:2222/system")) == (
        "h1.example.com",
        2222,
    )
    # IPv6 literal: brackets stripped, port parsed
    assert ssh_target(_hv(fqdn="::1", uri="qemu+ssh://root@[{fqdn}]:2222/system")) == (
        "::1",
        2222,
    )
    # non-ssh transports are not scannable
    assert ssh_target(_hv(uri="qemu:///system")) is None
    assert ssh_target(_hv(uri="qemu+tls://{fqdn}/system")) is None


def test_ssh_login_variants():
    assert ssh_login(_hv()) == ("root", "h1.example.com", 22)
    assert ssh_login(_hv(uri="qemu+ssh://{fqdn}:2222/system")) == (
        None,
        "h1.example.com",
        2222,
    )
    # +tls: the URI port is libvirt's, never the ssh port
    assert ssh_login(_hv(uri="qemu+tls://root@{fqdn}:16514/system")) == (
        "root",
        "h1.example.com",
        22,
    )
    assert ssh_login(_hv(uri="qemu:///system")) is None
    # The NBD address carries commands and their data, whatever the transport.
    for uri in ("qemu+ssh://root@{fqdn}/system", "qemu+tls://root@{fqdn}/system"):
        assert ssh_login(_hv(uri=uri, nbd_ip="fd33:9999:1::131")) == (
            "root",
            "fd33:9999:1::131",
            22,
        )
    assert ssh_login(_hv(uri="qemu:///system", nbd_ip="10.0.0.1")) is None


def test_ssh_hosts_lists_libvirts_and_the_command_host():
    assert ssh_hosts(_hv()) == [("h1.example.com", 22)]
    assert ssh_hosts(_hv(nbd_ip="10.0.0.1")) == [
        ("h1.example.com", 22),
        ("10.0.0.1", 22),
    ]
    tls = _hv(uri="qemu+tls://{fqdn}/system", nbd_ip="10.0.0.1")
    assert ssh_hosts(tls) == [("10.0.0.1", 22)]
    assert ssh_hosts(_hv(uri="qemu:///system")) == []


def test_scan_covers_the_nbd_address_and_libvirts_host(tmp_path):
    results = scan(
        [_hv(nbd_ip="10.0.0.1")],
        tmp_path / "ssh",
        runner=_keyscan_runner(
            {
                "h1.example.com": [("ssh-ed25519", KEY_A)],
                "10.0.0.1": [("ssh-ed25519", KEY_B)],
            }
        ),
        now="t0",
    )
    assert [(r.host, [p.key for p in r.pending]) for r in results] == [
        ("h1.example.com", [KEY_A]),
        ("10.0.0.1", [KEY_B]),
    ]


def test_scan_covers_tls_hosts(tmp_path):
    """A `+tls` host is reached over ssh for commands run on it, so its key is
    staged for confirmation like any other."""
    (r,) = scan(
        [_hv(uri="qemu+tls://{fqdn}/system")],
        tmp_path / "ssh",
        runner=_keyscan_runner({"h1.example.com": [("ssh-ed25519", KEY_A)]}),
        now="t0",
    )
    assert r.error is None and [p.key for p in r.pending] == [KEY_A]


def test_untrusted_login_covers_tls_hosts(tmp_path):
    """Commands reach a `+tls` host over ssh too, so its key must be trusted."""
    tls = _hv(fqdn="fd33::1", uri="qemu+tls://root@[{fqdn}]/system")
    assert untrusted_login(tls, tmp_path) == "fd33::1"
    (tmp_path / "known_hosts").write_text(f"fd33::1 ssh-ed25519 {KEY_A}\n")
    assert untrusted_login(tls, tmp_path) is None
    assert untrusted_login(_hv(uri="qemu:///system"), tmp_path) is None


def test_known_hosts_host_field():
    assert known_hosts_host("h1.example.com", 22) == "h1.example.com"
    assert known_hosts_host("h1.example.com", 2222) == "[h1.example.com]:2222"
    assert known_hosts_host("::1", 2222) == "[::1]:2222"


# ---- scan classification -----------------------------------------------------


def test_scan_new_key_goes_pending_not_trusted(tmp_path):
    ssh = tmp_path / "ssh"
    results = scan(
        [_hv()],
        ssh,
        runner=_keyscan_runner({"h1.example.com": [("ssh-ed25519", KEY_A)]}),
        now="t0",
    )
    (r,) = results
    assert r.error is None and r.trusted == []
    (p,) = r.pending
    assert (p.host, p.key_type, p.status) == ("h1.example.com", "ssh-ed25519", "new")
    assert p.fingerprint == fingerprint(KEY_A) and p.hypervisor == "h1"
    # staged for review, NOT written to known_hosts
    assert not (ssh / "known_hosts").exists()
    assert [e.fingerprint for e in list_pending(ssh)] == [fingerprint(KEY_A)]


def test_scan_reports_already_trusted_key(tmp_path):
    ssh = tmp_path / "ssh"
    ssh.mkdir()
    (ssh / "known_hosts").write_text(f"h1.example.com ssh-ed25519 {KEY_A}\n")
    (r,) = scan(
        [_hv()],
        ssh,
        runner=_keyscan_runner({"h1.example.com": [("ssh-ed25519", KEY_A)]}),
        now="t0",
    )
    assert [k.fingerprint for k in r.trusted] == [fingerprint(KEY_A)]
    assert r.pending == [] and list_pending(ssh) == []


def test_scan_trusts_comma_list_and_hashed_lines(tmp_path):
    ssh = tmp_path / "ssh"
    ssh.mkdir()
    salt = b"0123456789abcdefghij"  # 20 bytes, like OpenSSH's
    digest = hmac.new(salt, b"h1.example.com", hashlib.sha1).digest()
    hashed = f"|1|{base64.b64encode(salt).decode()}|{base64.b64encode(digest).decode()}"
    (ssh / "known_hosts").write_text(
        f"other.example,h1.example.com ssh-ed25519 {KEY_A}\n{hashed} ssh-rsa {KEY_B}\n"
    )
    (r,) = scan(
        [_hv()],
        ssh,
        runner=_keyscan_runner(
            {"h1.example.com": [("ssh-ed25519", KEY_A), ("ssh-rsa", KEY_B)]}
        ),
        now="t0",
    )
    assert {k.key_type for k in r.trusted} == {"ssh-ed25519", "ssh-rsa"}
    assert r.pending == []


def test_scan_changed_key_is_flagged_with_old_fingerprint(tmp_path):
    ssh = tmp_path / "ssh"
    ssh.mkdir()
    (ssh / "known_hosts").write_text(f"h1.example.com ssh-ed25519 {KEY_A}\n")
    (r,) = scan(
        [_hv()],
        ssh,
        runner=_keyscan_runner({"h1.example.com": [("ssh-ed25519", KEY_B)]}),
        now="t0",
    )
    (p,) = r.pending
    assert p.status == "changed"
    assert p.old_fingerprint == fingerprint(KEY_A)
    assert p.fingerprint == fingerprint(KEY_B)


def test_scan_error_paths(tmp_path):
    ssh = tmp_path / "ssh"
    # keyscan finds nothing → error result, sweep continues
    (r,) = scan([_hv()], ssh, runner=_keyscan_runner({}), now="t0")
    assert r.error and r.pending == [] and r.trusted == []

    # subprocess timeout → error result
    def timeout_runner(argv):
        raise subprocess.TimeoutExpired(argv, 5)

    (r,) = scan([_hv()], ssh, runner=timeout_runner, now="t0")
    assert r.error

    # non-ssh URI → nothing to scan
    (r,) = scan([_hv(uri="qemu:///system")], ssh, runner=_keyscan_runner({}), now="t0")
    assert r.error == "not an ssh URI"
    assert list_pending(ssh) == []


def test_scan_nondefault_port_uses_p_flag_and_bracket_host(tmp_path):
    ssh = tmp_path / "ssh"
    seen = []

    def run(argv):
        seen.append(argv)
        return subprocess.CompletedProcess(
            argv, 0, stdout=f"h1.example.com ssh-ed25519 {KEY_A}\n", stderr=""
        )

    (r,) = scan(
        [_hv(uri="qemu+ssh://root@{fqdn}:2222/system")], ssh, runner=run, now="t0"
    )
    assert "-p" in seen[0] and "2222" in seen[0]
    assert r.pending[0].host == "[h1.example.com]:2222"


def test_scan_keyscan_command_prefix(tmp_path):
    seen = []

    def run(argv):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="")

    scan(
        [_hv()],
        tmp_path / "ssh",
        keyscan_command="sudo ssh-keyscan",
        runner=run,
        now="t0",
    )
    assert seen[0][:2] == ["sudo", "ssh-keyscan"]


def test_rescan_dedupes_and_drops_now_trusted(tmp_path):
    ssh = tmp_path / "ssh"
    run = _keyscan_runner({"h1.example.com": [("ssh-ed25519", KEY_A)]})
    scan([_hv()], ssh, runner=run, now="t0")
    scan([_hv()], ssh, runner=run, now="t1")  # same key again → one entry, newest
    (p,) = list_pending(ssh)
    assert p.scanned_at == "t1"

    # trust it out-of-band; the next scan clears the pending entry
    ssh.mkdir(exist_ok=True)
    (ssh / "known_hosts").write_text(f"h1.example.com ssh-ed25519 {KEY_A}\n")
    scan([_hv()], ssh, runner=run, now="t2")
    assert list_pending(ssh) == []


def test_pending_pruned_when_trusted_via_hashed_known_hosts(tmp_path):
    ssh = tmp_path / "ssh"
    run = _keyscan_runner({"h1.example.com": [("ssh-ed25519", KEY_A)]})
    scan([_hv()], ssh, runner=run, now="t0")
    assert list_pending(ssh)  # staged
    # Trust it out-of-band via a HASHED host line (OpenSSH HashKnownHosts).
    salt = b"\x01" * 20
    digest = hmac.new(salt, b"h1.example.com", hashlib.sha1).digest()
    hashed = f"|1|{base64.b64encode(salt).decode()}|{base64.b64encode(digest).decode()}"
    (ssh / "known_hosts").write_text(f"{hashed} ssh-ed25519 {KEY_A}\n")
    scan([_hv()], ssh, runner=run, now="t1")
    assert list_pending(ssh) == []  # pruned despite the hashed host field


def test_pending_survives_restart(tmp_path):
    ssh = tmp_path / "ssh"
    scan(
        [_hv()],
        ssh,
        runner=_keyscan_runner({"h1.example.com": [("ssh-ed25519", KEY_A)]}),
        now="t0",
    )
    # a fresh read of the store (new process) sees the same entry
    assert json.loads((ssh / "known_hosts.pending.json").read_text())
    assert [e.fingerprint for e in list_pending(ssh)] == [fingerprint(KEY_A)]


# ---- confirm / reject --------------------------------------------------------


def _stage(ssh, keys, host="h1.example.com"):
    return scan([_hv()], ssh, runner=_keyscan_runner({host: keys}), now="t0")


def test_confirm_writes_known_hosts_and_clears_pending(tmp_path):
    ssh = tmp_path / "ssh"
    _stage(ssh, [("ssh-ed25519", KEY_A), ("ssh-rsa", KEY_B)])
    confirmed = confirm(ssh, fingerprints=[fingerprint(KEY_A)])
    assert [e.key_type for e in confirmed] == ["ssh-ed25519"]
    assert _known_hosts(ssh) == f"h1.example.com ssh-ed25519 {KEY_A}\n"
    assert [e.key_type for e in list_pending(ssh)] == ["ssh-rsa"]
    # secure modes on the trust store
    assert (ssh / "known_hosts").stat().st_mode & 0o777 == 0o600
    assert (ssh / "known_hosts.pending.json").stat().st_mode & 0o777 == 0o600


def test_confirm_unknown_fingerprint_raises(tmp_path):
    ssh = tmp_path / "ssh"
    _stage(ssh, [("ssh-ed25519", KEY_A)])
    with pytest.raises(ValueError, match="not pending"):
        confirm(ssh, fingerprints=["SHA256:doesnotexist"])
    # nothing was trusted
    assert not (ssh / "known_hosts").exists()


def test_confirm_by_host_and_all(tmp_path):
    ssh = tmp_path / "ssh"
    _stage(ssh, [("ssh-ed25519", KEY_A), ("ssh-rsa", KEY_B)])
    assert len(confirm(ssh, host="h1.example.com")) == 2
    assert list_pending(ssh) == []

    _stage(ssh, [("ecdsa-sha2-nistp256", KEY_C)])
    assert len(confirm(ssh, select_all=True)) == 1
    assert len(_known_hosts(ssh).splitlines()) == 3


def test_confirm_changed_key_replaces_stale_line(tmp_path):
    ssh = tmp_path / "ssh"
    ssh.mkdir()
    # the stale key sits on a multi-host line: only h1's token must go
    (ssh / "known_hosts").write_text(
        f"other.example,h1.example.com ssh-ed25519 {KEY_A}\n"
    )
    _stage(ssh, [("ssh-ed25519", KEY_B)])
    confirm(ssh, fingerprints=[fingerprint(KEY_B)])
    content = _known_hosts(ssh)
    assert f"other.example ssh-ed25519 {KEY_A}" in content  # other host kept
    assert f"h1.example.com ssh-ed25519 {KEY_B}" in content  # new key trusted
    assert f"h1.example.com ssh-ed25519 {KEY_A}" not in content  # stale gone


def test_reject_drops_without_trusting(tmp_path):
    ssh = tmp_path / "ssh"
    _stage(ssh, [("ssh-ed25519", KEY_A)])
    rejected = reject(ssh, select_all=True)
    assert [e.fingerprint for e in rejected] == [fingerprint(KEY_A)]
    assert list_pending(ssh) == []
    assert not (ssh / "known_hosts").exists()


def test_list_trusted_reports_hashed_hosts_opaquely(tmp_path):
    ssh = tmp_path / "ssh"
    ssh.mkdir()
    salt = base64.b64encode(b"x" * 20).decode()
    digest = base64.b64encode(b"y" * 20).decode()
    (ssh / "known_hosts").write_text(
        f"h1.example.com ssh-ed25519 {KEY_A}\n|1|{salt}|{digest} ssh-rsa {KEY_B}\n"
    )
    hosts = [(k.host, k.key_type) for k in list_trusted(ssh)]
    assert hosts == [("h1.example.com", "ssh-ed25519"), ("(hashed)", "ssh-rsa")]


# ---- URI pinning --------------------------------------------------------------


def test_augment_uri_adds_known_hosts_param(tmp_path):
    uri = augment_uri("qemu+ssh://root@h1/system", tmp_path)
    assert uri == f"qemu+ssh://root@h1/system?known_hosts={tmp_path}/known_hosts"
    # specials other than "/" are still URL-encoded
    spaced = tmp_path / "with space"
    assert "with%20space" in augment_uri("qemu+ssh://root@h1/system", spaced)


def test_augment_uri_preserves_existing_params_and_overrides(tmp_path):
    # existing params survive
    uri = augment_uri("qemu+ssh://root@h1/system?socket=/run/x", tmp_path)
    assert "socket=" in uri and "known_hosts=" in uri
    # an explicit known_hosts wins — URI is left alone
    assert (
        augment_uri("qemu+ssh://root@h1/system?known_hosts=/custom", tmp_path)
        == "qemu+ssh://root@h1/system?known_hosts=/custom"
    )


def test_augment_uri_always_strips_no_verify(tmp_path):
    # A caller-supplied no_verify is never honored: it is stripped and host-key
    # checking is pinned, whatever its value.
    for val in ("0", "1", "2", "maybe"):
        out = augment_uri(f"qemu+ssh://root@h1/system?no_verify={val}", tmp_path)
        assert "no_verify" not in out
        assert "known_hosts=" in out


def test_augment_uri_keyfile_only_when_present(tmp_path):
    assert "keyfile=" not in augment_uri("qemu+ssh://root@h1/system", tmp_path)
    (tmp_path / "id_ed25519").write_text("key")
    assert "keyfile=" in augment_uri("qemu+ssh://root@h1/system", tmp_path)


def test_private_key_prefers_ed25519_then_none(tmp_path):
    from nc_backup.hypervisor.hostkeys import private_key

    assert private_key(tmp_path) is None
    (tmp_path / "id_rsa").write_text("k")
    assert private_key(tmp_path).name == "id_rsa"
    (tmp_path / "id_ed25519").write_text("k")  # preferred over rsa
    assert private_key(tmp_path).name == "id_ed25519"


def test_augment_uri_leaves_non_ssh_alone(tmp_path):
    for uri in ("qemu:///system", "qemu+tcp://h1/system"):
        assert augment_uri(uri, tmp_path) == uri
    assert augment_uri("qemu+ssh://root@h1/system", None) == "qemu+ssh://root@h1/system"
