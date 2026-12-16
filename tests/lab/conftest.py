import pytest
from .labenv import LAB, LAB_SSH_DIR

from nc_backup.config import qemu_ssh_dir


@pytest.fixture(
    params=[
        "local",
        pytest.param(
            "ssh",
            marks=pytest.mark.skipif(
                "ssh" not in LAB, reason="needs root@localhost (NC_BACKUP_LAB=…,ssh)"
            ),
        ),
    ]
)
def hypervisor(request) -> dict:
    """The lab host as a cluster's hypervisor: reached directly, or over ssh
    with the lab's key and known_hosts (libvirt via localhost, nc-backup's own
    commands via the nbd_ip)."""
    if request.param == "local":
        return {"name": "local", "uri": "qemu:///system"}
    qemu_ssh_dir().parent.mkdir(parents=True, exist_ok=True)
    qemu_ssh_dir().symlink_to(LAB_SSH_DIR)
    return {
        "name": "ssh",
        "fqdn": "localhost",
        "uri": "qemu+ssh://root@{fqdn}/system",
        "nbd_ip": "127.0.0.1",
    }
