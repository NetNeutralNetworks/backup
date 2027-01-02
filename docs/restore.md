# Restore

A restore writes a backup chain back to a hypervisor, as a new VM, as disks,
or in place of the original. A file restore opens a chain read-only on the
backup server to download single files. To restore without the service, see
[Manual restore](manual-restore.md).

## What a restore makes

| Result (web UI) | KVM cluster | CloudStack zone |
|---|---|---|
| **New VM** | `define`: a libvirt domain `<name>-restored-<YYYYMMDD_HHMMSS>` (UTC) | `new_vm`: a CloudStack VM like the original |
| **Disks only** | `files_only`: the disk images, no VM | `volumes`: CloudStack volumes `<name>-<dev>`, not attached; or `files_only` |
| **Replace the original** | `define` with `redefine`: the VM defined again under its own name, on the restored disks | `replace`: the restored volumes attached in place of the VM's own, which stay detached |

- **Nothing is written over.** File disks land in `<pool path>/<uuid>/` of a
  libvirt storage pool on the target host, never at a path you give. Ceph RBD
  disks become new images `<image>-restored-<timestamp>`, in each disk's own
  Ceph pool or the libvirt rbd pool you choose. See [Ceph RBD](ceph.md).
- **Replace on KVM** leaves the original disks where they are. nc-backup
  neither stops nor checks the VM: shut it down first. A zone's `replace`
  needs the VM `Stopped` in CloudStack.
- **A name you give** is used as is. On KVM it is refused if the host has a
  domain of that name; in a zone, if the owner has a VM of that name. Zone
  names: letters, digits and hyphens, at most 63.
- **No disk is converted.** A file chain goes to a file pool, an RBD chain to
  an rbd pool. A backup with raw disks cannot become a new KVM VM: restore its
  disks only.
- **On failure:** an RBD restore that does not get to a defined VM removes the
  images it created. A CloudStack hand-over that fails keeps the volumes it
  imported and names them in the error. See [CloudStack](cloudstack.md).

## In the web UI

Start from **VMs → open a VM → Restore…**, from several VMs selected on the
**VMs** page (**Restore…** in the selection bar), or from **Restore** on an
orphaned backup. The wizard has five steps:

| Step | You choose |
|---|---|
| **Source** | The restore point: **Latest backup**, a chain's **whole chain**, or one of its points. The result, and for a new VM whether to **Start the new VM**. The disks, for disks only and a zone's replace; a new VM gets every disk |
| **Target** | **KVM cluster or CloudStack** server, the **Zone**, the **Host** (*Auto*: where the VM last ran, else a host with storage for it) and the **Name**. In a zone also **Disks become** (volumes or files only), **Domain**, **Account or project**, and for a new VM the **Compute offering** and **Template** (*As the original* by default) |
| **Storage** | A pool per disk on the target host; each starts on the pool it was on. A new VM's file disks on a KVM cluster go to one pool. Pools of the other storage kind show as *needs conversion* and cannot be chosen |
| **Network** | Per NIC: what it connects to (as it was, a bridge, a libvirt network, a CloudStack network, or **Leave this NIC out**) and its MAC (new, or kept). In a zone also the IP: new, kept or entered. On KVM the guest sets its own IP |
| **Review** | The server checks each restore as the job would and shows *ready* or *refused* with the reason. **Start restore** stays off while one is refused |

A single restore opens its job; follow the log there. **Replace the
original** is offered for one VM at a time, and only on its own cluster.

**Several VMs** take the same steps, one row each. A bar above each step sets
the restore point, result, target, host, pool or network on every VM at once
(**Apply**). A batch makes new VMs or disks only; it never replaces. A VM
without backups is left out, and on the review step **Leave out** drops a
refused one. One job is queued per VM.

## With nbctl

Global options (`-t`, `-v`, `--raw`) go before the command:
`nbctl -t backups list <uuid>`. In Docker, prefix
`sudo docker exec nc-backup-api`.

```bash
nbctl -t backups list <uuid>                       # chains: rotation, chain
nbctl backups get <uuid> 20261201_000000 20261214_010000   # its restore_points
nbctl restore <uuid> --list pools                  # pools on the target host
nbctl restore <uuid> --list source --rotation R --chain C  # saved disks and NICs
nbctl restore <uuid> --pool default --check        # check only, start nothing
nbctl restore <uuid> --pool default                # new VM from the latest backup
nbctl restore <uuid> --rotation R --chain C --until virtnbdbackup.2 --pool default
nbctl restore <uuid> --mode files_only --disk vdb --pool default
nbctl restore <uuid> --redefine --pool default     # replace the original (KVM)
nbctl restore <uuid> --pool default --start        # a new VM, started
nbctl restore <uuid> --pool default --name web-01-test --nic 1=bridge:br0,keep-mac
nbctl restore <uuid> --target-cluster cluster-b --target hv3 --pool default
nbctl restore <uuid1> <uuid2> --pool default       # one job each; no --redefine
nbctl jobs stream <job-id>                         # follow it
nbctl jobs cancel <job-id>
```

- `--mode`: `define` (default) or `files_only` on a KVM cluster; `new_vm`,
  `volumes`, `replace` or `files_only` in a zone.
- `--start` starts a new VM (`define` without `--redefine`, or `new_vm`)
  once it has its disks and NICs. Without it no VM is started. One that does
  not start fails the job and stays as it is. A restore whose virtnbdrestore
  logged an error starts no VM and fails, whatever the tool's exit code.
- `--until` takes a point from `restore_points` (`virtnbdbackup.N`, or
  `ncbackup.N` for RBD). A chain with one backup lists none; its `….0` is
  taken all the same. Without `--rotation`/`--chain` the newest chain of
  any repository is used; `--repository` picks one when a chain is in several.
- `--pool` is required for a file chain. For an RBD chain it is a libvirt rbd
  pool (`--list rbd-pools`); without it each disk goes to its own Ceph pool.
  `--disk-pool vdb=fast` moves one disk.
- `--nic N=…` numbers NICs from 1. Once one is given, a NIC not named is left
  out.
- `--target` defaults to the host the VM runs on, else the cluster's first.
- `--disk` is for `files_only`, `volumes` and `replace`.

Zone options (`--domain`, `--account`, `--project`, `--offering`,
`--template`, `--list networks|owners|offerings|templates`) are in
[CLI](cli.md#restore) and [CloudStack](cloudstack.md).

## What is checked before it starts

`--check` and the review step run the same checks as the job. A restore is
refused when:

- a backup, verify or restore of the VM is running (409; `--check` and the
  review step do not test this);
- the chain, restore point or repository does not exist, or an RBD chain's
  newest backup is incomplete (choose an earlier point);
- the mode does not fit the target (`define` in a zone, a zone mode on KVM),
  or an option does not fit the mode;
- the host is unknown, has no active pool of the chain's kind, or lacks a
  chosen bridge or network; its host key is not trusted;
- in a zone: the owner, offering, template, network or IP is unusable, the
  storage pool is not `Up`, or the VM to replace is missing or not stopped.

A restore that passes is queued and asks the hypervisor and CloudStack again
when it runs; a refusal then fails the job with the reason. See
[Troubleshooting](troubleshooting.md).

**Concurrency.** A restore takes one of the server's job slots
(`system.max_workers`, default the CPU count). A file-chain restore also takes
one NBD port from 20000-20099 on the target host; an RBD restore copies over
SSH. See [Networking](networking.md).

## File restore

On the VM page, open a chain under **Backups** and click **Browse files…**.
Pick the disk and restore point, then **Open mount**. The mount's page shows
its progress, then a file tree: tick files and folders and click
**Download selected**. One file downloads as is; anything else as one
`.tar.gz`. **Close mount** frees it.

```bash
nbctl mounts open <uuid> R C [--point virtnbdbackup.2] [--disk vdb]
nbctl mounts get <mount-id>                  # status: mapping, then ready
nbctl mounts ls <mount-id> nbd0p1/etc
nbctl mounts download <mount-id> nbd0p1/etc/hosts -o /tmp/hosts
nbctl mounts close <mount-id>
```

- Paths start with a partition directory (`nbd0p1`); `ls` without a path
  lists them. `download` needs at least one path and never overwrites a local
  file. In Docker the file lands in the container:
  `sudo docker cp nc-backup-api:/tmp/hosts .`
- A mount is one disk, read-only: the backup files are never changed. Swap,
  LVM, LUKS and RAID members are skipped.
- It runs on the backup server only and needs the `nbd` module, which
  `make install` loads. It cannot open while a job runs for the VM.
- Opening and every download are recorded in the audit log.

**Active mounts** at the top of the **Jobs** page lists open mounts. A mount
ends when it is closed, after `system.mount_idle_timeout_seconds` (default
1800; 0 never) without a listing or download, or when the API restarts.

| Setting (`system.`) | Default | |
|---|---|---|
| `mount_nbd_first`, `mount_nbd_last` | 0, 15 | `/dev/nbdN` devices for mounts: 16 at once |
| `mount_ready_timeout_seconds` | 600 | Wait for the disk to map; raise for very large disks. 0 waits |
| `mount_idle_timeout_seconds` | 1800 | Close an unused mount |

## Orphaned backups

A VM removed from the config keeps its backups: the **VMs** page lists them
under **Orphaned backups**, `nbctl orphans list` too. Retention never deletes
them.

- **Restore** from the row or the VM's page. The wizard asks for a target;
  **Replace the original** is not offered.
- From the CLI, give `--target-cluster` or `--target`:
  `nbctl restore <uuid> --target-cluster cluster-a --pool default`.
- File restore needs the VM in the config. Restore the disks instead.
- **Prune…** deletes all of an orphan's backups.

## Permissions

| Permission | Allows | Roles |
|---|---|---|
| `restore.run` | Start, check and batch restores; read what a restore point holds | operator, admin |
| `mount.run` | Open, browse, download from and close mounts | operator, admin |
| `job.cancel` | Cancel a restore | operator, admin |
| `catalog.purge` | Prune an orphan | admin |

A viewer sees restore jobs and mounts but cannot start them. For CloudStack
zones the API key needs the restore commands in
[CloudStack](cloudstack.md#the-api-key).
