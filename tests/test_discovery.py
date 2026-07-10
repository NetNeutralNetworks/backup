import subprocess

import pytest

from nc_backup import discovery
from nc_backup.config import Hypervisor
from nc_backup.discovery import DomainAmbiguous, DomainNotFound, locate, resolve_uri


def _cp(returncode, stdout=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


def _runner(defined_on: dict[str, str]):
    """Fake virsh: `defined_on` maps a connection URI -> domain name."""

    def run(argv):
        uri = argv[argv.index("-c") + 1]
        sub = argv[argv.index("-c") + 2]
        if sub == "domname":
            name = defined_on.get(uri)
            return _cp(0, name + "\n") if name else _cp(1)
        if sub == "domstate":
            return _cp(0, "shut off\n") if uri in defined_on else _cp(1)
        return _cp(1)

    return run


def _hvs():
    return [
        Hypervisor(name="a", fqdn="a.example.com"),
        Hypervisor(name="b", fqdn="b.example.com"),
    ]


def test_uri_substitution():
    hv = Hypervisor(name="a", fqdn="a.example.com")
    assert resolve_uri(hv) == "qemu+ssh://root@a.example.com/system"


def test_found_on_one_host():
    hvs = _hvs()
    loc = locate(hvs, "u-1", runner=_runner({resolve_uri(hvs[1]): "domB"}))
    assert loc.hypervisor.name == "b"
    assert loc.name == "domB"
    assert loc.state == "shut off"


def test_not_found_anywhere():
    with pytest.raises(DomainNotFound):
        locate(_hvs(), "u-1", runner=_runner({}))


def test_ambiguous_multiple_hosts():
    hvs = _hvs()
    both = {resolve_uri(hvs[0]): "domA", resolve_uri(hvs[1]): "domB"}
    with pytest.raises(DomainAmbiguous):
        locate(hvs, "u-1", runner=_runner(both))


def test_list_disks_parses_dumpxml():
    xml = """
    <domain>
      <devices>
        <disk type='file' device='disk'><target dev='vda' bus='virtio'/></disk>
        <disk type='file' device='disk'><target dev='vdb' bus='virtio'/></disk>
        <disk type='file' device='cdrom'><target dev='sda' bus='sata'/></disk>
      </devices>
    </domain>
    """

    def run(argv):
        assert argv[argv.index("-c") + 2] == "dumpxml"
        return _cp(0, xml)

    disks = discovery.list_disks(_hvs()[0], "u-1", runner=run)
    assert disks == ["vda", "vdb"]  # cdrom excluded


def test_virsh_command_prefix_is_used():
    seen = []

    def run(argv):
        seen.append(argv)
        return _cp(1)

    with pytest.raises(DomainNotFound):
        locate(_hvs(), "u-1", virsh_command="sudo virsh", runner=run)
    assert seen[0][:2] == ["sudo", "virsh"]
    assert seen[0][2:4] == ["-c", "qemu+ssh://root@a.example.com/system"]
