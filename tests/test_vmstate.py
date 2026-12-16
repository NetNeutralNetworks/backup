import subprocess

import pytest

from nc_backup.hypervisor import vmstate

DOMAIN = """<domain><os>
  <loader readonly='yes' type='pflash'>/usr/share/OVMF/OVMF_CODE.fd</loader>
  <nvram template='/usr/share/OVMF/OVMF_VARS.fd'> /var/lib/libvirt/qemu/nvram/g_VARS.fd </nvram>
  <initrd></initrd>
</os><devices>%s</devices></domain>"""
UUID = "11111111-1111-1111-1111-111111111111"


def test_boot_files_are_the_paths_the_os_element_names():
    assert vmstate.boot_files(DOMAIN % "") == {
        "OVMF_CODE.fd": "/usr/share/OVMF/OVMF_CODE.fd",
        "g_VARS.fd": "/var/lib/libvirt/qemu/nvram/g_VARS.fd",
    }
    assert vmstate.boot_files("<domain/>") == {}


@pytest.mark.parametrize(
    "os_xml",
    [
        "<kernel>relative/vmlinuz</kernel>",
        "<kernel>/boot/../etc/shadow</kernel>",
        "<kernel>/boot/a\nb</kernel>",
        "<kernel>/a/boot</kernel><initrd>/b/boot</initrd>",  # one saved name
    ],
)
def test_unsafe_or_ambiguous_paths_are_refused(os_xml):
    with pytest.raises(vmstate.InvalidPath):
        vmstate.boot_files(f"<domain><os>{os_xml}</os></domain>")


def test_tpm_state_location():
    emulator = "<tpm><backend type='emulator' version='%s'>%s</backend></tpm>"
    assert vmstate.tpm(DOMAIN % "", UUID) is None
    assert (
        vmstate.tpm(DOMAIN % "<tpm><backend type='passthrough'/></tpm>", UUID) is None
    )
    device = vmstate.tpm(DOMAIN % emulator % ("2.0", "<encryption secret='s1'/>"), UUID)
    assert device == vmstate.Tpm(f"/var/lib/libvirt/swtpm/{UUID}/tpm2", False, "s1")
    assert vmstate.tpm(DOMAIN % emulator % ("1.2", ""), UUID).path.endswith("/tpm1.2")
    listing = "tpm2-00.permall\n.lock\ntpm2-00.volatilestate\nnotes.txt\n"
    assert vmstate.tpm_files(device, listing) == {
        "swtpm-tpm2-00.permall": f"{device.path}/tpm2-00.permall",
        "swtpm-tpm2-00.volatilestate": f"{device.path}/tpm2-00.volatilestate",
    }
    one = vmstate.tpm(
        DOMAIN % emulator % ("2.0", "<source type='file' path='/srv/tpm/state'/>"),
        UUID,
    )
    assert (one.path, one.is_file) == ("/srv/tpm/state", True)
    assert vmstate.tpm_files(one, "") == {"swtpm-statefile": "/srv/tpm/state"}
    assert one.host_path("statefile") == "/srv/tpm/state"


def test_saved_tpm_files_of_one_restore_point():
    names = [
        "swtpm-tpm2-00.permall.ncbackup.1",
        "swtpm-tpm2-00.permall.ncbackup.11",
        "swtpm-evil.sh.ncbackup.1",
        "vda.full.data",
    ]
    with pytest.raises(vmstate.InvalidPath, match="not a TPM state file"):
        vmstate.saved_tpm_files(names, 1)
    assert vmstate.saved_tpm_files(names[:2], 1) == {
        "tpm2-00.permall": "swtpm-tpm2-00.permall.ncbackup.1"
    }


def _run(op, path, **kwargs):
    return subprocess.run(
        vmstate.host_argv(op, str(path)), capture_output=True, **kwargs
    )


def test_host_script_reads_lists_and_never_overwrites(tmp_path, monkeypatch):
    state = tmp_path / "state" / "tpm2"
    assert _run("read", state / "f").returncode == 3
    assert _run("list", state).returncode == 3
    assert _run("write", state / "f", input=b"one").returncode == 0
    assert (state / "f").read_bytes() == b"one"
    modes = [p.stat().st_mode & 0o777 for p in (state.parent, state, state / "f")]
    assert modes == [0o711, 0o700, 0o600]
    assert _run("write", state / "f", input=b"two").returncode == 17
    (state / "dangling").symlink_to(tmp_path / "elsewhere")
    assert _run("write", state / "dangling", input=b"x").returncode == 17
    assert not (tmp_path / "elsewhere").exists()
    assert _run("read", state / "f").stdout == b"one"
    assert _run("list", state).stdout.split() == [b"dangling", b"f"]
    assert _run("read", state).returncode == 3  # a directory is not a file
    monkeypatch.setattr(vmstate, "MAX_BYTES", 2)
    too_big = _run("read", state / "f")
    assert too_big.returncode == 1 and b"more than 2" in too_big.stderr
    with pytest.raises(vmstate.InvalidPath):
        vmstate.host_argv("read", "/a/../b")
