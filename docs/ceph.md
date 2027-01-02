# Ceph RBD

A VM whose disks are all Ceph RBD images is backed up with RBD snapshots and
`rbd export-diff`, not virtnbdbackup. The engine is picked on every run from
the VM's disks. A VM with both RBD and other disks is not backed up.

## Requirements

- **`rbd` on each hypervisor** (`ceph-common`, Ceph 12.1 Luminous or later),
  with access to the VMs' pools. nc-backup runs it as root over SSH, so the
  hypervisor's host key must be confirmed ([Host keys](hypervisors.md#host-keys)).
- **Ceph credentials** come from the disk's `<auth>` in the VM definition: the
  cephx key is read from the libvirt secret it names into a 0600 file under
  `/run` and never leaves the host. A disk without `<auth>` uses the host's
  `/etc/ceph`. An `<auth>` must name its secret by `uuid`.
- **An active libvirt rbd pool** on the target hypervisor for each Ceph pool a
  restore writes to.
- The backup server needs no Ceph packages, key or network: the data streams
  over SSH. RBD jobs use no NBD port.

Pool, image, snapshot and user names must be plain (letters, digits, `.`,
`_`, `-`); a disk with another name is refused.

## Backups

One run, restore point `N` of a chain:

1. **Clear** leftover `ncbackup-*` snapshots on each image, except the parent
   an incremental starts from. Other snapshots are never touched.
2. **Snapshot** every disk at one moment as `ncbackup-<chain>-<N>`: the guest
   agent freezes the filesystems (`virsh domfsfreeze`) for the snapshot only.
   Without an agent, a VM with several disks is suspended and resumed; a
   single disk is snapshotted as it is (crash-consistent). A shut-off VM is
   not touched.
3. **Export** each disk with `rbd export-diff` (since the parent snapshot for
   an incremental), up to 4 disks side by side. The files are published once
   every disk is complete.
4. **Move the anchor:** the parent snapshot is removed, so each image keeps one
   `ncbackup-*` snapshot, that of the newest point.

A `copy` keeps no snapshot and leaves the chain's anchor alone. A
differential exports from the anchor and removes its own snapshot again. A
`threshold` is checked with `rbd diff` before the snapshot. `raw` does not
apply.

An incremental becomes a full when the VM's disks or images changed, or an
image lost the anchor snapshot.

**Chain files:**

| File | Content |
|---|---|
| `chain.meta.json` | Engine `rbd`, the full's compression, each disk's `pool/image` |
| `<dev>.full.data`, `<dev>.copy.data` | The full export |
| `<dev>.inc.ncbackup.<N>.data` | Incremental `N` |
| `<dev>.diff.ncbackup.<N>-<time>.data` | A differential on top of `N` |
| `<file>.sha256` | SHA-256 of the export stream, before compression |
| `<file>.idx` | Extent index, for browsing files |
| `vmconfig.ncbackup.<N>.xml` | The VM definition |
| `<dev>.ncbackup.<N>.rbd.json` | `rbd info`: size, features, object size, data pool |

Firmware, NVRAM, TPM state, autostart and, through the guest agent, OS
details and BitLocker recovery keys are saved beside them. Recovery keys are
plain text: protect the repository. Libvirt secrets are not saved.

**Compression.** With `compress`, the backup server compresses each file
with zstd at `compress_level` (default 1); `compress_chunk_size` does not
apply. The file keeps its name;
`zstd -dc` gives the stream back. A chain may hold plain and compressed files.

**Verify.** Each new file is read back, unpacked, parsed as an RBD diff and
checked against its `.sha256`. An on-demand verify checks every file of the
chain.

## Snapshots

| Event | What happens to `ncbackup-*` snapshots |
|---|---|
| Backup fails or is cancelled | The run removes its own snapshot and partial files; the anchor stays, and the next backup continues the chain. If that cleanup fails, or the service stopped mid-run, the next backup is a full |
| New full | Removes every leftover `ncbackup-*` snapshot on the images, older chains' anchors included |
| Retention removes old chains | Nothing on Ceph: a newer full already cleared the images the VM still has |
| Chain deleted (web UI, API), VM removed from the config | Its snapshots are removed, best-effort, through a hypervisor of the cluster |
| Orphan whose cluster is gone | Nothing: remove it with `rbd snap rm` |

Cancelling never interrupts a freeze. If the service dies with a guest
frozen or suspended, it releases the guest at the next start or before the
VM's next backup.

An image with snapshots cannot be removed: before deleting a VM's image in
Ceph, remove its `ncbackup-*` snapshot.

## Restores

- **Never over an existing image.** Each disk goes into a new image
  `<image>-restored-<YYYYmmdd_HHMMSS>`, in its own Ceph pool or in the libvirt
  rbd pool chosen for the restore. All images are created first; a taken name
  fails the restore before anything is written.
- Each image is created with the saved object size, features, striping and,
  in its own pool, data pool. The chain's files are then applied in order
  with `rbd import-diff`, up to 4 disks side by side, and the imported
  `ncbackup-*` snapshots removed.
- **`define`** defines the VM, not started unless `start` asks for it, as
  `<name>-restored-<YYYYmmdd_HHMMSS>`, or under the `name` given; `redefine` keeps the original name, which libvirt
  refuses while that VM exists. `files_only` creates the images only. In a
  CloudStack zone the images become volumes; see [CloudStack](cloudstack.md#restoring-into-a-zone).
- An RBD chain restores only into Ceph RBD pools, of any cluster.
- A failed or cancelled restore removes the images it created, and only those.
- When the VM's Ceph user can't reach the target pool, or the host lacks its
  libvirt secret, the restore uses the credentials of the libvirt pool, and the
  VM defined does too.

To restore by hand, without the service, see
[Ceph RBD chains](manual-restore.md#ceph-rbd-chains).
