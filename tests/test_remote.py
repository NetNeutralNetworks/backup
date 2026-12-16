"""remote: run a command on a hypervisor, locally or over pinned ssh."""

import shlex

from nc_backup.config import Hypervisor
from nc_backup.hypervisor import remote


def _hv(uri="qemu+ssh://root@{fqdn}/system"):
    return Hypervisor(name="h1", fqdn="h1.example.com", uri=uri)


def _ssh_dir(tmp_path, key=True):
    ssh = tmp_path / "ssh"
    ssh.mkdir()
    if key:
        (ssh / "id_ed25519").write_text("k")
    return ssh


def test_ssh_prefix_local_is_empty(tmp_path):
    assert remote.ssh_prefix(_hv("qemu:///system"), _ssh_dir(tmp_path)) == []


def test_ssh_prefix_pins_key_and_known_hosts(tmp_path):
    ssh = _ssh_dir(tmp_path)
    prefix = remote.ssh_prefix(_hv("qemu+ssh://root@{fqdn}:2222/system"), ssh)
    assert prefix[:5] == ["ssh", "-p", "2222", "-i", str(ssh / "id_ed25519")]
    assert f"UserKnownHostsFile={ssh / 'known_hosts'}" in prefix
    assert "StrictHostKeyChecking=yes" in prefix and "BatchMode=yes" in prefix
    assert prefix[-2:] == ["--", "root@h1.example.com"]


def test_ssh_prefix_tls_host_uses_port_22(tmp_path):
    prefix = remote.ssh_prefix(
        _hv("qemu+tls://{fqdn}:16514/system"), _ssh_dir(tmp_path)
    )
    assert prefix[1:3] == ["-p", "22"] and prefix[-1] == "h1.example.com"


def test_ssh_prefix_none_without_key_or_dir(tmp_path):
    assert remote.ssh_prefix(_hv(), None) is None
    assert remote.ssh_prefix(_hv(), _ssh_dir(tmp_path, key=False)) is None


def test_command_quotes_for_the_remote_shell():
    """ssh joins trailing args and hands them to a remote shell, so values from
    the domain XML must be quoted; locally it's an execve."""
    hostile = "/img/a.qcow2;touch /tmp/pwned"
    argv = ["qemu-img", "info", hostile]
    assert remote.command([], argv) == argv
    wrapped = remote.command(["ssh", "--", "root@h"], argv)
    assert wrapped[:3] == ["ssh", "--", "root@h"]
    assert len(wrapped) == 4  # one command word, not split
    assert shlex.split(wrapped[3]) == argv  # metacharacters are data, not syntax
