# CLI

`nbctl` calls the backup API; every API endpoint has a command. On a backup
server it connects to `https://localhost:8443` with the admin certificate, so
it needs no options. In Docker, run it in the API container:

```bash
sudo docker exec nc-backup-api nbctl status
sudo docker exec -it nc-backup-api bash      # or a shell (sudo make shell)
```

From another host, see [Certificates](certificates.md#nbctl-from-another-host).

`nbctl --help` and `nbctl <command> --help` list every command and option.
Global options: `-t` prints lists as tables, `-v` prints the API call, `--raw`
the raw response.

## Inventory

```bash
nbctl clusters add --json '{"name": "cluster-a"}'
nbctl hypervisors add cluster-a --json '{"name": "hv1", "fqdn": "hv1.example.com"}'
nbctl domains cluster-a                       # libvirt domains on the cluster
nbctl vms add cluster-a --json '{"uuid": "...", "schedule": "0 1 * * *"}'
nbctl vms list cluster-a -t
nbctl repositories                            # backup repositories
```

`add` and `update` also read YAML or JSON from a file (`--file`) or stdin.
Adding a hypervisor collects its host key; confirm it before the first backup
(see [Hypervisors](hypervisors.md#host-keys)).

A VM with a `schedule` (cron) is backed up by the service's own scheduler; no
cron entries are needed. A VM without one is backed up only on demand.

## Backups and jobs

```bash
nbctl backup <uuid> [--level full|inc|diff|copy|auto]   # now
nbctl backup <uuid> <uuid> …                            # one job per VM
nbctl backup <uuid> --at 2026-12-24T22:00:00Z           # later, once
nbctl jobs list -t                            # history, newest first
nbctl jobs stream <job-id>                    # live output
nbctl jobs cancel <job-id>
nbctl events                                  # every job's events, live

nbctl backups list [<uuid>]                   # chains, across repositories
nbctl backups get <uuid> <rotation> <chain>
nbctl verify <uuid> [--rotation R --chain C]  # check a chain's checksums
nbctl storage [<uuid>]                        # usage
nbctl cleanup [--force]                       # retention: dry run, or apply
nbctl orphans list                            # backups of removed VMs
```

## Restore

```bash
nbctl restore <uuid> --list pools             # storage pools on the target
nbctl restore <uuid> --pool <pool>            # into <pool>/<uuid>
nbctl restore <uuid> --rotation R --chain C --until <checkpoint> --pool <pool>
nbctl restore <uuid> --name web-copy --disk-pool vdb=fast \
      --nic 1=bridge:br0,keep-mac --nic 2=network:lab   # a NIC not named is left out
nbctl restore <uuid> --mode files_only --pool <pool>    # disks only, no VM
nbctl restore <uuid> … --check                # check only, start nothing
nbctl restore <uuid> <uuid> …                 # one job per VM, same options
```

- `--list` also shows `rbd-pools`, `bridges` and `networks` on a KVM host, and
  `source` (the disks and NICs saved with a chain).
- A Ceph RBD backup restores to new images in each disk's original pool, or
  in the libvirt rbd pool given with `--pool`.
- `--target-cluster` and `--target` restore to another cluster or hypervisor.

**CloudStack zones** take `--mode new_vm|volumes|replace|files_only` and the
owner, offering, template and networks:

```bash
nbctl restore <uuid> --list networks --project <id>
nbctl restore <uuid> --mode new_vm --project <id> --nic 1=network:<id>,ip=10.0.0.5
nbctl restore <uuid> --target-cluster <zone> --mode new_vm --pool <pool> \
      --domain <id> --account <name> --offering <id> --template <id> \
      --nic 1=network:<id>                    # a KVM VM as a new CloudStack VM
```

## Browsing files

```bash
nbctl mounts open <uuid> <rotation> <chain> [--point <checkpoint>] [--disk vdb]
nbctl mounts ls <mount-id> etc
nbctl mounts download <mount-id> etc/hosts
nbctl mounts close <mount-id>
```

A mount is read-only. It needs the `nbd` module on the backup server, which
`make install` loads.

## Settings and host keys

```bash
nbctl config get [section]                    # secrets redacted
nbctl hostkeys pending
nbctl hostkeys confirm SHA256:...
nbctl audit                                   # who changed what
```
