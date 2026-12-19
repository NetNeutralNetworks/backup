import shutil
import subprocess

import pytest

from nc_backup import config
from nc_backup.cli import client
from nc_backup.hypervisor import clientkey


def test_ensure_generates_once(tmp_path):
    ssh = tmp_path / "qemu-ssh"
    key = clientkey.ensure(ssh)
    assert key == ssh / "id_ed25519"
    assert key.stat().st_mode & 0o777 == 0o600
    assert ssh.stat().st_mode & 0o777 == 0o700
    before = key.read_bytes()
    assert clientkey.ensure(ssh) is None
    assert key.read_bytes() == before

    line, fp = clientkey.public_key(ssh)
    assert line == (ssh / "id_ed25519.pub").read_text().strip()
    assert line.startswith("ssh-ed25519 ") and fp.startswith("SHA256:")


@pytest.mark.skipif(not shutil.which("ssh-keygen"), reason="needs ssh-keygen")
def test_public_key_matches_ssh_keygen(tmp_path):
    clientkey.ensure(tmp_path)
    derived = subprocess.run(
        ["ssh-keygen", "-y", "-f", str(tmp_path / "id_ed25519")],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()[:2]
    assert clientkey.public_key(tmp_path)[0].split()[:2] == derived


def test_an_existing_key_is_kept(tmp_path):
    (tmp_path / "id_rsa").write_text("operator key")
    assert clientkey.ensure(tmp_path) is None
    assert not (tmp_path / "id_ed25519").exists()
    with pytest.raises(ValueError, match="id_rsa"):
        clientkey.public_key(tmp_path)


def test_no_key(tmp_path):
    assert clientkey.public_key(tmp_path) is None


def test_ssh_key_init_cli(capsys):
    args = client.build_parser().parse_args(["ssh-key", "init"])
    assert args.func(args) == 0
    out = capsys.readouterr()
    assert out.out.startswith("ssh-ed25519 ") and "generated" in out.err
    assert (config.qemu_ssh_dir() / "id_ed25519").exists()
    assert args.func(args) == 0
    assert "already present" in capsys.readouterr().err
