# Backups

How nc-backup takes, schedules, keeps and deletes backups. Settings live in
the API config ([Configuration](configuration.md)) and are edited in the web
UI or with `nbctl`.

## Chains and rotation

A **chain** is a full backup plus the incrementals taken on top of it. It is
the unit that is restored, verified and deleted. A **rotation** period groups
chains: when the `rotation` cron passes a boundary, the next backup starts a
new period folder with a new full.

```
{repository.dir}/{uuid}/
  {rotation}/{chain}/     a chain: data files, checksums, VM definition, chain.meta.json
  checkpoints/            virtnbdbackup's checkpoint store (auto VMs)
```

Both folder names are UTC timestamps (`%Y%m%d_%H%M%S`): `{rotation}` is the
period's start, `{chain}` the moment its full started.

| `type` | A backup is | Rotation | A chain is |
|---|---|---|---|
| `auto` (default) | a full when a new chain starts, else an incremental | `rotation` cron, default `0 0 1 * *` (monthly) | one full and its incrementals; a period can hold several |
| `copy` | a standalone full, without checkpoints or bitmaps | none: `rotation` must be unset; each copy gets its own folder | one copy |

**Levels.** A manual or one-off backup can override the type with a level:
`auto`, `full`, `inc`, `diff` (changes since the chain's last full or
incremental) or `copy`. Scheduled runs always use the VM's `type`.

**Checkpoints.** An incremental needs a libvirt checkpoint and the qcow2 dirty
bitmap from the previous backup on the hypervisor, and virtnbdbackup's copy in
`checkpoints/`. Raw (non-qcow2) disks have no bitmap.

### When a new full starts

An `auto` VM continues its latest chain with an incremental, unless:

- the rotation period has no chain yet;
- `full` or `copy` is requested;
- the VM's last backup failed, was interrupted, or was cancelled without
  being undone (see [Failures and cancels](#failures-and-cancels));
- the backup includes raw disks (`raw: true`);
- the VM's disks moved between Ceph RBD and file storage.

A new full starts a new chain in the same period; the older chain and its
restore points stay. A `copy` taken of an `auto` VM is a chain of its own and
is never continued.

## Settings

Backup settings are inherited: the built-in default, then the cluster's
`protection.settings`, then the VM's rule, then the VM's own entry. A setting
a level leaves out comes from the level above. The web UI shows where each
effective setting comes from.

```yaml
backup_server:
  config:
    backup:
      retention: { count: 2, unit: months }   # server default; null keeps forever
      min_free_percent: 10
      misfire_grace_time: 3600
  clusters:
    - name: cluster-a
      # hypervisors: …
      protection:
        mode: selected
        settings: { schedule: "0 2 * * *", compress: true, threshold: 1048576 }
        rules:
          - name: databases
            match: { name: "db-*" }
            settings: { schedule: "0 */6 * * *", retention: { count: 14, unit: days } }
      vms:
        - uuid: 550e8400-e29b-41d4-a716-446655440000
          name: fw01
          type: copy
          schedule: "30 1 * * sun"
          retention: { count: 4, unit: rotations }
```

| Setting | Default | Does |
|---|---|---|
| `type` | `auto` | `auto` or `copy` |
| `schedule` | unset: manual only | cron, UTC |
| `rotation` | `0 0 1 * *` | cron, UTC; `auto` only |
| `retention` | `backup.retention` | see [Retention](#retention) |
| `threshold` | unset | bytes; skip an incremental when less changed |
| `compress`, `compress_level`, `compress_chunk_size` | off, level 1, 32 MiB | see [Compression](#compression-raw-disks-and-verify) |
| `raw` | `false` | also back up raw disks |
| `verify` | `true` | verify each backup after it is written |
| `repository` | the default repository | where new backups go |
| `disks` (VM entry only) | `[]`: all | target devices to back up, e.g. `[vda]` |

**Threshold.** With `threshold` set, an incremental or differential that
would write less than that many changed bytes writes nothing and ends
`skipped`: no alert, no verify, chain untouched. A full is never skipped. The
API takes bytes; the web UI and `nbctl` accept sizes like `1MB`.

## Scheduling

- **Cron in UTC.** `schedule` and `rotation` are five-field cron expressions,
  evaluated in UTC; `rotation` also takes a sixth field, seconds, at the end. Set day-of-month or day-of-week, not both (refused).
  Weekdays count as in cron: `0` and `7` are Sunday, `1` is Monday; names
  (`sun`, `mon-fri`) work too. A range may wrap (`fri-mon`, `22-2`), and
  `mon#1` is the first Monday of the month. Refused: a range of one value
  (`mon-mon`: give the value), random times (`R`), dates that never occur
  (`0 1 31 2 *`) and a year field.
- **Missed runs.** A run missed while the API was down fires once when it
  starts again, if it is less than `backup.misfire_grace_time` (default 3600
  s) late; several missed runs coalesce into one. Older runs are dropped and
  the next regular time applies.
- **Busy VM.** A scheduled run for a VM that already has a job ends
  `skipped`, without an alert.
- **Stopped CloudStack VM.** Its scheduled run fails, or ends `skipped` with
  `skip_stopped: true` on the cluster's `protection`.
- **Queued backups** wait for a free slot (see [Concurrency](#concurrency))
  and survive a restart of the API.

The **Scheduled** page ([Web UI](web-ui.md#pages)) shows each VM's next run
and the pending one-off backups.

### One-off backups

**Back up…** on the VMs page, **Schedule backup** on the Scheduled page, or:

```bash
nbctl backup <uuid> [--level full]                   # now
nbctl backup <uuid> --at 2026-12-24T22:00:00Z        # later, once
```

A time without a zone is UTC; the web UI takes the browser's local time.

- **Now:** the backup is queued at once. Several VMs at once each become a
  one-off due now.
- **Later:** the request is stored as `pending` and listed on the Scheduled
  page until it starts; it can be cancelled there until then. It survives
  restarts, and one whose time passed while the API was down runs when it
  starts.
- **Outcome:** `fired` (a job was queued), `skipped` (the VM was busy),
  `missed` (the VM is no longer backed up, or the backup could not be
  submitted) or `cancelled`. Started backups are in the job history.

### Concurrency

| Cap | Setting | Default |
|---|---|---|
| All jobs on the server | `system.max_workers` | CPU count |
| Backups per hypervisor | `system.max_concurrent_backups_per_hypervisor`, or the hypervisor's `max_concurrent_backups` | 2 |
| Backups per repository | the repository's `max_concurrent` | 4 |

## Failures and cancels

| What happened | Cleanup | Next backup |
|---|---|---|
| Backup failed | Hypervisor recovery: aborts the block job, removes the VM's `virtnbdbackup.*` checkpoints and bitmaps, empties `checkpoints/`. A new chain's partial folder is deleted. | Full, new chain |
| Incremental cancelled | Its checkpoint is reverted and its partial files removed | Incremental, same chain |
| … revert failed, or the process had to be killed | Hypervisor recovery | Full, new chain |
| Full or copy cancelled | Partial chain folder deleted | Full, new chain |
| Cancelled during verify | None; the chain is complete | Incremental, same chain |
| Verify failed | None; the chain is kept for inspection | Full, new chain |
| API stopped mid-backup | A cancel, as above, and an alert | As for a cancel |
| API crashed mid-backup | Job marked `interrupted` | Full, new chain, after recovery |
| Never started (cancelled while queued, no space, VM not found) | Nothing was written | As before the run |
| `skipped` (busy, threshold, stopped) | None | As before the run |

A failed backup's earlier restore points in the same chain stay restorable.
Some failures (a stale block job, a leftover bitmap, a taken NBD port) get
one automatic recovery and retry within the same job. Failures raise alerts
when `notifications` is configured.

## Retention

Retention deletes whole chains, never single backups.

| `unit` | Keeps |
|---|---|
| `rotations` | the newest `count` chains |
| `days`, `weeks`, `months` | chains whose full started less than `count` units ago (months are calendar months) |

- **`rotations` counts chains.** An `auto` VM with no extra fulls has one
  chain per period, so `count: 3` keeps about three periods. Each extra full
  (a failure, a manual `full` or `copy`, raw disks) is one more chain. For a
  `copy` VM each copy is a chain.
- **Age is the full's age.** A chain goes, incrementals included, once its
  full is older than the limit. With monthly rotation and `2 months`, restore
  points reach back between one and two months.
- **Server default:** `backup.retention`, 2 months unless set. A VM, rule or
  cluster default can override it; `retention: null` in `backup` keeps
  forever.
- **When:** after every successful backup, for that VM, across all
  repositories that hold its chains. Not after a failed, skipped or
  verify-failed backup.
- **Manually:** **Retention cleanup…** on the Repositories page, or
  `nbctl cleanup` (dry run) then `nbctl cleanup --force`. VMs with a running
  job are skipped. Deleting needs the `catalog.delete` permission.
- **Safeguard:** the newest chain with at least one complete backup is never
  deleted, whatever the policy.
- **Removed VMs:** a VM that stops being backed up (deleted, its cluster
  deleted, excluded, its rule removed) keeps all its backups. They are listed
  as orphans, which retention does not touch; delete them by hand. A change
  that stops backing up a VM with a running job is refused until the job ends.

## Compression, raw disks and verify

- **Compression.** `compress: true` writes lz4 (zstd for Ceph RBD disks) at
  `compress_level` 1–16, default 1. Higher levels are smaller and slower.
  Changing it keeps the chain: each data file records how it is stored. The
  VM page shows the newest chain's ratio (logical → stored), each backup job
  its own.
- **Compression chunk size.** `compress_chunk_size` is the disk data per lz4
  frame, in bytes: a multiple of 64 KiB from 64 KiB to 32 MiB. 32 MiB is the
  default and the most nc-backup accepts. Browsing a backup's files unpacks a
  whole frame per read, so smaller chunks make that faster and the backup a
  little larger. The web UI takes a number in KiB or MiB. Not for Ceph RBD VMs.

  > **Warning:** backups written with smaller compression chunks may fail to
  > restore with `virtnbdrestore` 2.58 or earlier. Use the version bundled
  > with nc-backup, or one that supports variable-sized compression frames.
- **Raw disks.** `raw: true` also backs up raw disks, which have no dirty
  bitmap. A VM with any then gets fulls only, each a new chain; `inc` or
  `diff` requests are refused. Not available for Ceph RBD VMs.
- **Verify.** With `verify: true` each backup is checked in the same job
  (`virtnbdrestore -o verify` on the chain). The job reads `succeeded` only
  once verify passes. Verify any chain on demand from the VM page or with
  `nbctl verify <uuid>`.

## Repositories and space

- **Default and per VM.** VMs back up to `repositories.default_repository`
  (required with more than one repository) unless their `repository` names
  another. Changing it sends new backups there, starting with a full; old
  chains stay restorable and still count for retention.
- **Free-space guard.** A backup is refused at start if the repository volume
  would drop below `backup.min_free_percent` (default 10) once it and every
  other running or queued backup to that repository finish. A full reserves
  its disks' size, an incremental virtnbdbackup's estimate; compression is not
  counted. `0` turns the guard off.
- **Sizing.** Plan for a full per rotation period, plus incrementals, for as
  long as retention keeps them. The dashboard's **Days until full** projects
  the soonest repository from a linear fit of its last 90 days of usage (∞
  when flat or shrinking). The Repositories page shows usage per VM; the
  Metrics page shows growth over time.
