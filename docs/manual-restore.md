# Manual restore

Backups are plain virtnbdbackup chains on disk, under
`{repository.dir}/{uuid}/{rotation}/{chain}/`. When the service cannot
restore, use the virtnbdbackup tools directly. They are in the image; run them
in the API container, which has the repositories, the SSH key and the NBD
devices:

```bash
sudo make shell                     # the API runs
sudo docker compose --profile api run --rm --name nc-backup-restore \
  nc-backup-api bash                # it does not
```

A second shell in the same container is `sudo make shell` again, or
`sudo docker exec -it nc-backup-restore bash` for the temporary one.

In the container, repositories are under `/mnt/backup`; the SSH key and the
trusted host keys are in `/etc/ncubed/nc-backup/api/qemu-ssh/`:

```bash
SSH=/etc/ncubed/nc-backup/api/qemu-ssh
```

## KVM chains

Look at the chain first:

```bash
CHAIN=/mnt/backup/${VM_UUID}/${ROTATION}/${CHAIN_NAME}
ls ${CHAIN}                                 # vda.full.data, vda.inc.virtnbdbackup.1.data, …
virtnbdrestore -i ${CHAIN} -o dump          # its disks and restore points
virtnbdrestore -i ${CHAIN} -o verify        # check its checksums
```

Restore it to a hypervisor. `-o` is a directory on that hypervisor; the disks
are written there and the VM is defined, not started:

```bash
virtnbdrestore \
  -U "qemu+ssh://root@${HV_FQDN}/system?keyfile=${SSH}/id_ed25519&known_hosts=${SSH}/known_hosts" \
  --ssh-private-key ${SSH}/id_ed25519 \
  --nbd-port 20099 \
  -i ${CHAIN} -o /var/lib/libvirt/images/restore/ \
  -c -D -N ${VM_NAME}-restored
```

- **`--nbd-port`**: a free port in the NBD range the hypervisor's firewall
  allows (20000-20099). virtnbdrestore's own default, 10809, is not in it. Add
  `--nbd-ip <address>` when the hypervisor has an `nbd_ip`, and `--tls` when
  it has `nbd_tls`.
- **`-c -D -N`**: adjust the VM's config to the restored disks, define it, and
  name it. A new name keeps it apart from the original domain if that still
  exists. Leave out `-D` to only write the disks.
- **An earlier restore point:** `-u virtnbdbackup.<N>` stops after that
  incremental; `dump` lists them. The full alone is `-u virtnbdbackup.0`.
- **One disk:** `-d vda`.
- **Raw disks** (backed up with `raw` on) are restored as they were copied:
  add `-r`.
- **The URI** gives libvirt the key and the trust store. virtnbdrestore's own
  SSH session takes the key from `--ssh-private-key` and goes to the
  hypervisor's `virsh hostname` name; see
  [Host keys](hypervisors.md#host-keys).
- **Another hypervisor:** give its URI with `-U`. Its host key must be in the
  trust store, and it needs the storage path given with `-o`.

## Files from a KVM chain

Map a disk to a block device and mount it. Give the full and the incrementals
up to the point wanted, in order, comma-separated:

```bash
virtnbdmap -d /dev/nbd0 -p 10900 \
  -f ${CHAIN}/vda.full.data,${CHAIN}/vda.inc.virtnbdbackup.1.data
```

virtnbdmap keeps running. Reads come from the backup files; writes go to a
temporary overlay, so the backup is never changed. In a second shell (see
above), mount it read-only:

```bash
mkdir -p /mnt/restore
mount -o ro /dev/nbd0p1 /mnt/restore        # a partition, or /dev/nbd0 itself
# … copy the files out …
umount /mnt/restore
```

XFS and ext4 left unclean by a running VM refuse a plain read-only mount; add
`norecovery` (XFS) or `noload` (ext4).

Then stop virtnbdmap with Ctrl-C: it disconnects the device. Unmount first;
disconnecting a mounted device loses the mount. Give each mapping its own
device and `-p` port.

## Ceph RBD chains

An RBD chain holds one `rbd export-diff` file per disk and restore point.
Apply them in order to a new image, on a host with `rbd` and access to the
pool:

```bash
cd ${CHAIN}
cat chain.meta.json                 # disk → the pool/image it came from
sha256sum -c *.sha256               # files are intact (uncompressed files only)

cat vda.ncbackup.0.rbd.json         # object size, features, data pool
rbd create --size 1 ${POOL}/${NEW_IMAGE}   # import-diff resizes it; add
                                           # --object-size, --image-feature … to match
rbd import-diff vda.full.data ${POOL}/${NEW_IMAGE}
rbd import-diff vda.inc.ncbackup.1.data ${POOL}/${NEW_IMAGE}   # … up to the point wanted
rbd snap purge ${POOL}/${NEW_IMAGE}        # drop the imported ncbackup-* snapshots
```

A file from a backup with `compress` is zstd (`file` tells; a chain can hold
both). Unpack it on the way; its `.sha256` is that of the unpacked stream:

```bash
zstd -dc vda.full.data | sha256sum              # equals vda.full.data.sha256
zstd -dc vda.full.data | rbd import-diff - ${POOL}/${NEW_IMAGE}
```

Repeat per disk, then define the VM from `vmconfig.ncbackup.<N>.xml` with its
disks pointed at the new images.

To pick out files instead, map a disk's files to a block device. This needs
`nbdkit` with its Python plugin, `qemu-nbd` and the `nbd` module, all in the
API container. It keeps running like virtnbdmap; mount from a second shell the
same way, and stop it with Ctrl-C:

```bash
/opt/venv/bin/python -m nc_backup.ceph.rbdmap -f vda.full.data,vda.inc.ncbackup.1.data -d /dev/nbd0 -p 10900
```

Through the service, an RBD restore writes each disk to a new image
`<image>-restored-<timestamp>` in its original pool and defines the VM as
`<name>-restored-<timestamp>`; existing images are never written.
