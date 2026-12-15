"""Runs against the lab's Ceph cluster (`sudo make -C scripts ceph`), as root:
set NC_BACKUP_LAB=ceph. Skipped otherwise."""

import os
import subprocess

import pytest

from nc_backup import discovery, rbd, rbddiff
from nc_backup.config import Hypervisor

pytestmark = pytest.mark.skipif(
    "ceph" not in os.environ.get("NC_BACKUP_LAB", "").split(","),
    reason="needs the lab's Ceph cluster (NC_BACKUP_LAB=ceph)",
)

GUEST_RBD = "cafe0000-0000-4000-8000-000000000005"


def test_snapshot_and_export_of_a_guest_disk(tmp_path):
    hv = Hypervisor(name="local", uri="qemu:///system")
    disks = discovery.list_disks(hv, GUEST_RBD)
    assert [(d.dev, d.type, d.problem) for d in disks] == [
        ("vda", "network", None),
        ("vdb", "network", None),
    ]
    image = disks[1].rbd  # the data disk: nothing writes to it

    def run(args: list[str]) -> bytes:
        argv = rbd.host_argv(image, args)
        return subprocess.run(argv, check=True, capture_output=True, timeout=120).stdout

    def snaps() -> list[str]:
        return rbd.parse_snap_names(run(rbd.snap_ls(image)).decode())

    first, second = rbd.snap_name("labtest", 0), rbd.snap_name("labtest", 1)
    assert rbd.parse_du_bytes(run(rbd.du(image)).decode()) > 0
    try:
        run(rbd.snap_create(image, first))
        assert first in snaps()
        full = tmp_path / "vdb.full.data"
        full.write_bytes(run(rbd.export_diff(image, first)))
        diff = rbddiff.read(full)
        assert (diff.from_snap, diff.to_snap) == (None, first)
        assert 0 < diff.data_bytes <= diff.size

        assert rbd.parse_diff_bytes(run(rbd.diff(image, first)).decode()) == 0
        run(rbd.snap_create(image, second))
        inc = tmp_path / "vdb.inc.data"
        inc.write_bytes(run(rbd.export_diff(image, second, first)))
        diff = rbddiff.read(inc)
        assert (diff.from_snap, diff.to_snap) == (first, second)
        assert not diff.extents
    finally:
        for snap in (first, second):
            subprocess.run(
                rbd.host_argv(image, rbd.snap_rm(image, snap)), capture_output=True
            )
    assert not [s for s in snaps() if s.startswith(rbd.SNAP_PREFIX)]
    assert not [f for f in os.listdir("/run") if f.startswith("nc-backup-ceph.")]
