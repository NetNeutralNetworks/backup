"""Which parts of the lab exist (NC_BACKUP_LAB, a comma list of qcow, ceph, nbd,
ssh and cloudstack), and helpers the lab tests share."""

import os
import subprocess

import pytest

from nc_backup.config import root

LAB = os.environ.get("NC_BACKUP_LAB", "").split(",")
# The lab's ssh key and known_hosts, and its qemu+tls client certificate, read
# before each test gets its own root.
LAB_SSH_DIR = root() / "api" / "qemu-ssh"
LAB_TLS_DIR = root() / "api" / "qemu-tls"

needs_nbd = pytest.mark.skipif(
    "nbd" not in LAB, reason="needs /dev/nbd15 (NC_BACKUP_LAB=…,nbd)"
)


def virsh(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["virsh", "-c", "qemu:///system", *args], capture_output=True, text=True
    )
