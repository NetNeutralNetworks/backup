# Manual restore

Backups are plain virtnbdbackup chains on disk, under
`{repository.dir}/{uuid}/{rotation}/{chain}/`. When the service is
unavailable, restore them with the virtnbdbackup tools directly.

## KVM chains

```bash
CHAIN=${BACKUP_DIR}/${VM_UUID}/${ROTATION}/${CHAIN_NAME}

# Restore to the latest point (-u <checkpoint> for an earlier one)
virtnbdrestore -U qemu+ssh://root@${HV_FQDN}/system -cD \
  -i ${CHAIN} -o /var/lib/libvirt/images/restore/

virtnbdrestore -i ${CHAIN} -o dump      # what the chain holds
virtnbdrestore -i ${CHAIN} -o verify    # check it

# Map a disk to a block device to pick out files
modprobe nbd
virtnbdmap -f ${CHAIN}/vda.full.data
```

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
`nbdkit` with its Python plugin, `qemu-nbd` and the `nbd` module:

```bash
python src/nc_backup/ceph/rbdmap.py -f vda.full.data,vda.inc.ncbackup.1.data -d /dev/nbd0 -p 10900
```

Through the service, an RBD restore writes each disk to a new image
`<image>-restored-<timestamp>` in its original pool and defines the VM as
`<name>-restored-<timestamp>`; existing images are never written.
