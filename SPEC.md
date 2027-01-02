# nc-backup — Specification

`nc-backup` is a long-lived scheduling service and control-plane for backing up
libvirt/QEMU virtual machines with [virtnbdbackup]. It owns *when* and *how*
VMs are backed up, exposes an HTTPS+mTLS control API and a web UI, and keeps
its configuration editable as YAML. This document specifies its behaviour, interfaces,
and configuration.

[virtnbdbackup]: https://github.com/abbbi/virtnbdbackup

---

## 1. Overview

- Backs up VMs on one or more libvirt hypervisors via `virtnbdbackup`
  (full / incremental / copy), restores them, browses and prunes backups, and
  reports storage usage.
- VMs whose disks are **Ceph RBD** images are backed up with RBD snapshots and
  `rbd export-diff` instead (§6 "Ceph RBD backups"); the engine is picked per
  run from the VM's disks.
- A VM is identified by its **libvirt domain UUID**, not a host — so its backup
  history survives the VM migrating between hypervisors in a cluster.
- Runs as two independent processes: the **backup API** (`serve-api`) and the
  **gateway** (`serve-gateway`, web UI + API proxy), plus a **client CLI** (`client`).
- Single control-plane transport: **HTTPS with mandatory mutual TLS**. No plain
  HTTP, no Unix socket.
- Configuration is two YAML files, one per service. The API's is also stored
  in SQLite, next to the job history, and the two are kept the same (§4).
  SQLite never says what backups exist.

### Requirements

- `virtnbdbackup` **≥ 2.58** on whatever host runs the runner (needed for
  `virtnbdmap -a`); `compress_chunk_size` needs one with `--chunk-size`, to
  write the backup and to restore it
- `libvirt-clients` (`virsh`) for discovery and recovery.
- For Ceph RBD VMs: `rbd` (`ceph-common`, Ceph 12.1 Luminous or later: restore
  passes `import-diff --sparse-size`) **on the hypervisor**, reachable as root
  over SSH. The backup server needs no Ceph packages, key or network.
  Browsing a compressed RBD chain needs `nbdkit`'s Python to be ≥ 3.14 too
  (`compression.zstd`).
- Python ≥ 3.14. Runtime deps: `fastapi`, `uvicorn` (+ `uvloop` for the event
  loop; not the full `[standard]`), `httpx2`, `apscheduler` (3.11.x), `croniter`,
  `PyYAML`, `cryptography`, `starlette`, `authlib`, `itsdangerous`. `pydantic` is
  transitive via FastAPI. SSE uses FastAPI's built-in `EventSourceResponse`
  (`fastapi.sse`) — no separate SSE package.

---

## 2. Concepts & data model

### Cluster / hypervisor / VM

A cluster is the unit that holds hosts, protection rules and VMs. A **KVM
cluster** lists its hypervisors by hand. A **CloudStack zone** is a cluster
with a `cloudstack` link: its hypervisors and VMs are read from CloudStack and
`hypervisors` stays empty.

```yaml
clusters:
  - name: <cluster>
    hypervisors:                         # a KVM cluster's hosts
      - name: <hv-name>                 # unique within the cluster
        fqdn: <host>                     # optional; substituted into {fqdn}
        uri: "qemu+ssh://root@{fqdn}/system"   # libvirt connection template
        nbd_ip: <ip>                     # optional; backup data network: --nbd-ip and ssh commands, else fqdn / URI host
        nbd_tls: false                   # optional; append --tls
        max_concurrent_backups: <n>      # optional; overrides system default
    cloudstack:                          # instead of hypervisors: a CloudStack zone
      server: <virtual_infrastructure name>
      zone: <zone name in CloudStack>    # a zone belongs to one cluster
      uri: "qemu+ssh://root@{fqdn}/system"   # for every host of the zone
      address: name | ip                 # what CloudStack reports for a host that becomes its {fqdn}
      nbd_tls: false
      max_concurrent_backups: <n>        # optional, per host
      hosts:                             # optional: how single hosts differ
        <host name>: { fqdn, nbd_ip, max_concurrent_backups }
    protection:                          # which VMs are backed up, and how
      mode: selected | all               # all: every VM seen on the cluster, new ones included
      exclude: [<uuid>, …]               # never backed up
      skip_stopped: false                # CloudStack: skip a scheduled run of a stopped VM
      settings: { <backup settings> }    # the cluster's default
      rules:
        - name: <rule>                   # unique within the cluster
          match:                         # exactly one of:
            vms: [<uuid>, …]             #   VMs picked by hand (a uuid in one rule only)
            project: <CloudStack project>
            account: <CloudStack account>   # VMs outside any project
            name: "<glob>"               #   on the VM name: * ? [seq]
          exclude: false                 # true: these VMs are not backed up
          settings: { <backup settings> }
    vms:                                 # VMs picked by hand
      - uuid: <domain-uuid>              # PRIMARY KEY, unique across all clusters
        name: <last-known-name>          # informational
        disks: []                        # target dev names; empty = all
        <backup settings>                # the ones this VM sets itself

# backup settings, with the value that applies when no level sets one
type: auto | copy                # auto
compress: false                  # lz4; zstd for Ceph RBD disks
compress_level: <1-16>           # with compress only; 1 when left out
compress_chunk_size: <bytes>     # with compress only, file disks: --chunk-size, a multiple
                                 # of 65536 up to 33554432 (32 MiB: the service's limit, and the tool's when left out)
raw: false                       # also back up raw (non-qcow2) disks: full/copy only
verify: true                     # post-backup verify phase
schedule: "<5-field cron>"       # unset: manual only
rotation: "0 0 1 * *"            # rotation-period cron (auto only). MUST be unset for `copy`.
retention: { count: N, unit: … } # unset: the server's `backup.retention`
threshold: <bytes>               # --threshold (min inc/diff change)
repository: <name>               # unset: the default repository
```

- **Which VMs are backed up.** The most specific statement about a VM wins:
  `protection.exclude`, then an entry in `vms`, then the first matching rule
  (picked VMs, then project, account, name glob), then `mode`. A VM in `vms` is
  backed up even when an exclude rule matches it.
- **Settings are inherited.** A VM's effective settings are the built-in
  defaults, overridden by `protection.settings`, then by its rule's `settings`
  (the most specific matching rule that is not an exclude rule), then by its
  own entry. A setting a level writes, `null` included, is set there; one it
  leaves out is inherited. Saved config keeps only the settings each level
  sets. Across levels, `rotation` is dropped for a `copy` VM and
  `compress_level` and `compress_chunk_size` when `compress` is off.
- **Config as written and as backed up.** The API edits the config as written
  (`/clusters…`). Jobs, schedules, the catalog and `GET /inventory` use it as
  backed up: every protected VM with its effective settings, and a zone's hosts
  as hypervisors. A VM picked by hand in one cluster is never also backed up by
  another cluster's rule.
- **The VMs seen on a cluster** are read by `Inventory` every
  `system.inventory_refresh_seconds` (default 300): CloudStack for a zone, the
  hypervisors' libvirt domains for a KVM cluster. A config change reads only
  what was never read. Views are served from the last read, also while a read
  is under way; only a view of a cluster never read, or `?refresh=true`, reads
  first. The last reads are kept in `inventory.json` in the state dir, so
  schedules resume after a restart; a failed read keeps the VMs last seen, and
  a KVM host that could not be read keeps its VMs.
- **A host in a zone and in a KVM cluster.** The domains CloudStack runs (its
  VMs, system VMs and virtual routers, of every configured server) are their
  zone's: a KVM cluster does not list them and its rules do not match them,
  unless a VM is picked by hand in it. While a server has not been read yet,
  its domains can't be told apart, so a KVM cluster takes up no VM it had not
  seen before and reports that.
- **A zone's hosts.** Every KVM host CloudStack lists for the zone
  (`listHosts type=Routing`) is reached with the zone's `uri`, at its CloudStack
  name or IP address. A host whose name is not safe to hand to ssh is listed
  with the reason and never contacted. The SSH host keys of hosts newly seen
  are collected for confirmation; nothing is trusted (§SSH host-key trust).
- **`skip_stopped`.** A stopped CloudStack VM has no libvirt domain. Its
  scheduled run fails, or with `skip_stopped` is recorded `skipped`.

- `threshold` (bytes, optional): the minimum amount of *changed* data required
  to run an incremental/differential (virtnbdbackup `--threshold`). When less
  than this has changed since the last checkpoint the inc/diff writes nothing
  and the job ends **`skipped`**. It gates incremental runs only — a **full is
  never skipped** (no parent checkpoint); nc-backup emits the flag for
  inc/diff/auto runs (an `auto` VM's incrementals) but never for an explicit
  full/copy. The API takes **bytes only**; the CLI/UI accept human sizes
  (`"1MB"`, `"2.3GiB"`) and convert before sending.

- A VM is defined **on a cluster**, not pinned to a hypervisor. At run time
  `discovery` (via `virsh`) locates which hypervisor currently defines the UUID.
  A backup or restore asks the hypervisor the VM was last seen on first: a VM
  running there runs nowhere else, so no other host is asked. In any other
  state, or not found there, every hypervisor of the cluster is asked, and a
  UUID defined on more than one fails the job.
- `fqdn` is optional: a local `qemu:///system` URI needs none. `{fqdn}` in a URI
  template substitutes empty (never the literal `"None"`) when unset.
- The `uri` is validated (fail closed): its transport must be one of `qemu`,
  `qemu+ssh`, `qemu+tls`; the host/fqdn/username must not start with `-` or carry
  whitespace/shell metacharacters; and it may carry **no query parameters** (the
  server pins `known_hosts`/`keyfile`/`pkipath` itself at connection time).
- **Uniqueness (enforced at validation):** cluster name; hypervisor name within
  its cluster; VM `uuid` globally across all clusters.

### Virtual infrastructure

The platforms that manage the clusters' VMs. CloudStack is the only type.

```yaml
virtual_infrastructure:
  - type: cloudstack                 # the only type
    name: <name>                         # unique
    url: https://<host>/client/api       # http only to a loopback address
    api_key: <key>                       # secret
    secret_key: <key>                    # secret
    ca_cert: <PEM>                       # optional; trusted instead of the system store
```

- A CloudStack management server is called with one API key. The inventory
  reads `listVirtualMachines` with `listall=true`, then again with
  `projectid=-1` for project VMs. Requests are signed (HMAC-SHA1, signature
  version 3, 5-minute expiry); the secret key never leaves the server. Calls
  that change state are sent as a POST, so the key and signature are in no URL.
- **The key's role.** The key needs these commands and no other:

  | For | Commands |
  |---|---|
  | inventory and backup | `listVirtualMachines`, `listSystemVms`, `listRouters`, `listHosts`, `listStoragePools`, `listZones` |
  | restore `volumes` | `importVolume`, `queryAsyncJobResult` |
  | restore `replace` | the above, `listVolumes`, `detachVolume`, `attachVolume` |
  | restore `new_vm` | the above, `deployVirtualMachine`; `deleteVolume` to remove the unwritten disk the VM is deployed with, which is left detached without it; `startVirtualMachine` for `start` |
  | choosing a restore's owner, offering, template or networks | `listDomains`, `listAccounts`, `listProjects`, `listNetworks`, `listServiceOfferings`, `listTemplates` |

  The built-in *Read-Only Admin* role covers the first row. For the rest, give
  the key's account a role of type *Admin* with one `allow` rule per command
  and a last rule `*` `deny`. Without that last rule CloudStack gives an Admin
  role every admin command no rule names. The lab's key has exactly this role
  (`scripts/lab.sh`, `CS_ROLE_RULES`), and `tests/lab` runs with it.
- A CloudStack VM's `id` is the UUID of its libvirt domain, and its
  `instancename` (`i-<account>-<n>-VM`) the domain name. nc-backup matches on
  the UUID: a CloudStack VM is the domain of that UUID on a cluster's hypervisor
  and the configured `Vm` of that UUID.
- The CloudStack name is `name`, as the CloudStack UI lists it; `displayname`
  is kept too. Discovered domains carry the CloudStack VM of their UUID, and
  a VM added from them takes its CloudStack name.
- Each read lists the server's VMs, system VMs, virtual routers, KVM hosts,
  storage pools and zones (`listVirtualMachines`, `listSystemVms`,
  `listRouters`, `listHosts type=Routing`, `listStoragePools`, `listZones`). A
  failed read keeps what was last read, reports the error, and is retried
  after 60 s.
- **A zone host's storage pools** are CloudStack's, from the last read: the
  host is not asked. A pool reaches a host by its scope: the zone's, those of
  the host's CloudStack cluster, and the host's own local storage (matched by
  the host's IP address). CloudStack's pool id is the name of the libvirt pool
  on the host, which is what a restore is given. A restore still checks the
  pool on the host when it starts.
- **A zone VM's description** is saved with each backup, as `cloudstack.json`
  in the chain: its name, zone, service offering, template, networks, security
  groups, owner, boot type and a custom offering's CPU and memory. A restore
  as a new VM reads it when CloudStack no longer has the VM. A backup does not
  fail when it cannot be read; the job's log says so.
- A zone is backed up once a cluster links to it (`clusters[].cloudstack`);
  removing a server is refused while a cluster does.
- Changing `url` needs both keys in the same request, so stored keys are never
  sent to a server they were not issued for.

### Storage layout (keyed by UUID)

```
{repository.dir}/
  {uuid}/
    {rotation}/{chain}/          # a backup chain: a full + its increments
      *.full.data, *.inc.*.data, *.chksum, *.qcow.json, vmconfig.*.xml …
      chain.meta.json            # engine, compression, RBD disk → image map
    checkpoints/                 # virtnbdbackup --checkpointdir (chained VMs;
                                 # a `copy` uses its own per-backup dir instead)
    meta.json                    # last-known {name,cluster,raw,deleted_at} (orphans)
```

Job logs (`logs/{uuid}/{job_id}.log`) and the databases (`history.db`,
`metrics.db`) live in the state dir (`NC_BACKUP_STATE_DIR`), not in a
repository.

- **rotation** — the rotation-cron period folder (`%Y%m%d_%H%M%S` of the period
  start). Groups one or more chains. A `copy` VM has **no rotation** — each copy
  is a standalone full, so its period folder is just that backup's timestamp
  (one chain per period), keeping every copy in its own folder.
- **chain** — a self-contained full + its increments, folder named by the
  full's timestamp. A rotation period may hold multiple chains.
- Cluster is **not** in the path, so a VM moving clusters keeps its history.
- `checkpoints/` and `logs/` are reserved names beside chains; `state/` is
  reserved at the top level. All filesystem walkers skip them consistently.

### Chains (full vs incremental)

The engine (`jobs._resolve_chain`) decides the level and chain folder itself,
rather than relying on virtnbdbackup's empty-folder heuristic. A **new full →
new chain folder** when:

- full/copy is explicitly requested, or
- the VM's `type` is `copy`, or
- the rotation period has no chain yet, or
- the VM's **last non-skipped backup was broken** (failed / cancelled / interrupted — chain
  suspect; not a run that took its own work back, see below), or
- the latest chain was written by the **other engine** (the VM's disks moved
  between Ceph RBD and file/block storage), or
- the backup includes **raw disks** (`raw: true`, raw file/block disks among
  those backed up). A raw disk has no dirty bitmap, so an incremental would
  leave it at the full's state: such a VM gets fulls and copies only, and an
  inc/diff request for it is refused.

Otherwise it **continues the latest chain** (incremental). A broken chain is
superseded by a fresh full *without* discarding the earlier chain's good restore
points; multiple chains coexist in one rotation period.

Each chain's base (full/copy) records the engine (`virtnbd` | `rbd`) and the
compression it was written with in a `chain.meta.json` marker in the chain
folder (`catalog.chain_engine`). The marker drives the engine decision above;
an unmarked chain reads as `virtnbd`. A change of `compress`,
`compress_level` or `compress_chunk_size` keeps the chain: every data file says by itself how it is
stored, so a chain may hold plain and compressed files and is restored, verified and
mounted the same. `compress_chunk_size` is how much disk data goes into one
lz4 frame: a read of a mapped backup unpacks a whole frame, so smaller frames
make a mount faster and the backup a little larger. It does not apply to Ceph
RBD disks, whose backup job says so and leaves it out.

---

## 3. Architecture

### Processes (`python -m nc_backup <cmd>`)

| Command | Role |
|---|---|
| `serve-api` | Backup control-plane API (HTTPS+mTLS + scheduler). |
| `serve-gateway` | Gateway: web UI + reverse proxy to the API over mTLS. |
| `client`    | API client CLI (talks to the local API by default). |

Logging is configured once at the entrypoint (`log.configure_logging`); every
module uses a named `logging.getLogger(__name__)`. The `client` command prints
to stdout/stderr instead of logging.

### Modules (`src/nc_backup/`)

Top level — configuration, the app and its history store:

- `config.py` — Pydantic models, YAML load + atomic write, secret redaction.
- `store.py` — `JobStore` (SQLite, WAL) with `PRAGMA user_version` migrations;
  keyset-paginated history, the stored config.
- `config_store.py` — keeps the stored config and the config file the same: at
  start and on every change.
- `serve.py` — uvicorn wiring, HTTPS/mTLS socket setup, graceful shutdown.
- `api.py` + `routers/` — FastAPI app factory and feature routers.

`auth/` — who may call the API:

- `auth/security.py` — mTLS peer-cert extraction + authorization dependencies.

`hypervisor/` — what is done on a hypervisor:

- `hypervisor/discovery.py` — `virsh` UUID → (hypervisor, domain name, state); `list_disks`
  (per disk: target dev, libvirt type, and the Ceph image + auth of an RBD disk),
  `list_domains`; concurrent per-hypervisor probes with a configurable timeout.
- `hypervisor/recovery.py` — conservative hypervisor cleanup after failure/cancel.
- `hypervisor/remote.py` — runs a command on a hypervisor: an execve when local, else ssh
  with the managed `known_hosts` and key, the command quoted for the remote shell.
- `hypervisor/vmstate.py` — pure: the firmware, NVRAM, kernel, initrd and TPM-state files a
  domain XML names, their names in a chain, and the host script that reads
  them and writes them back without overwriting.
- `hypervisor/hostkeys.py` — SSH host-key trust store (scan → confirm) + URI augmentation.

`virtual_infrastructure/` — virtual infrastructure the VMs live in:

- `virtual_infrastructure/cloudstack.py` — signed CloudStack API client; lists
  VMs, KVM hosts, storage pools and zones, and waits out the job of a call
  that changes state.
- `virtual_infrastructure/restore.py` — the CloudStack side of a restore:
  import a disk as a volume, replace a stopped VM's disks, deploy a new VM.
- `virtual_infrastructure/inventory.py` — `VirtualInfrastructureCache`: what each server
  last reported. `Inventory`: the VMs seen on each cluster, and the config as backed up.
- `protection.py` — pure: a cluster's rules plus the VMs seen on it give each VM's status,
  deciding rule and effective settings.

`ceph/` — Ceph RBD commands, file format and mapper:

- `ceph/rbd.py` — pure Ceph RBD argv construction (snapshots, `export-diff`, `diff`,
  `du`) and JSON parsing; validates every pool/image/snapshot/monitor name. Its
  host script runs `rbd` on the hypervisor with the key read from the libvirt
  secret into a 0600 file under `/run`.
- `ceph/rbddiff.py` — reader and structure check for `rbd export-diff` (v1) files;
  `ChainImage` reads a chain of them as one disk.
- `ceph/rbdmap.py` + `ceph/rbdmap_plugin.py` — the mapper for RBD chains: an nbdkit Python
  plugin over `ChainImage`, bound to `/dev/nbdN` with `qemu-nbd`. Both run
  outside the service's interpreter and import nothing from the package.

`jobs/` — running and scheduling backups, restores and verifies:

- `jobs/engine.py` — pure backup/restore argv construction from the runner template
  (placeholder substitution + standard args); rotation/chain folder naming;
  argv secret redaction; parsing of the tools' `--json` log records.
- `jobs/manager.py` — `JobManager`: runs a job's phases as subprocesses
  (progress classification), cancels it, and orchestrates failure recovery,
  retries and retention. The rest of it is mixed in:
  `jobs/submit.py` (a backup, restore or verify checked, planned and queued),
  `jobs/gates.py` (per-UUID mutex, NBD port pool, slots per hypervisor and
  repository), `jobs/slots.py` (the gate that reads its limit live),
  `jobs/events.py` (live output pub/sub, lifecycle and audit streams),
  `jobs/history.py` (the history DB and job logs),
  `jobs/metrics.py` (sampling, summaries, chain sizes, `vm_state`),
  `jobs/space.py` (free-space guard), `jobs/rbd.py` (the Ceph RBD backup,
  verify and restore phases) and `jobs/cloudstack.py` (a restore's hand-over
  to CloudStack, the VM description saved with a backup). `jobs/job.py` holds
  the `Job` they share, `jobs/errors.py` `JobConflict`/`JobError`.
- `jobs/scheduler.py` — APScheduler `AsyncIOScheduler`: per-VM cron triggers for
  recurring backups + per-request date triggers for one-off backups,
  re-registered from the durable store on start/reload so they survive a restart.
- `jobs/notifications.py` — pluggable failure alerts (JSM).

`repository/` — the backups on disk:

- `repository/catalog.py` — filesystem-derived chain listing, chain detail
  (`virtnbdrestore -o dump`, or the rbd diff headers of an RBD chain), the
  per-chain marker, delete, retention, orphan handling.
- `repository/storage.py` — volume `disk_usage`; per-VM used bytes (single-stat scandir walk).
- `repository/cache.py` — `RepositoryCache`: background-refreshed per-VM
  repository snapshot (timer + `job.finished` debounce), mtime-keyed
  `ChainSizeCache`, projected over the metrics store (recorded generations +
  restart rehydrate); `DiscoveryCache`: per-cluster VM discovery read-model.
- `repository/mount.py` — `MountManager`: read-only file-restore mounts. Maps a chain to a
  `/dev/nbdN` (from a device pool) with `virtnbdmap` (`ceph/rbdmap.py` for an RBD
  chain), mounts its filesystems
  read-only, serves a path-guarded browse/download surface, and reaps idle
  sessions. Best-effort idempotent teardown; all mounts torn down on shutdown.

`metrics/` — recorded metrics:

- `metrics/store.py` — `MetricsStore`: derived trends + read-models (per-VM
  `vm_state` with last backup/verify, repository usage, per-job resource
  series, backup summaries with authoritative logical/stored bytes +
  compression, compute-once per-chain `chain_stats`, host scalar + per-device
  series); `MetricsBus`: in-process fan-out of fresh samples to the SSE
  `/metrics/stream`.
- `metrics/resource.py` — per-process `/proc/<pid>/io` + `inet_diag` socket sampler,
  plus host-wide collectors (`/proc/stat` incl. per-core, loadavg, meminfo
  with swap/cache, diskstats, net/dev, `statvfs`, own-process stats).

The separate programs:

- `cli/` — standalone client + local PKI (`cli/ca.py`, `cli/pki.py`): CA/leaf
  primitives, `tls init` bootstrap of the server cert + `pki init` bootstrap of
  the client CA + the three client certs (`cryptography`). The server never
  imports these.
- `gateway/` — the gateway (Starlette app + static vanilla-JS web UI). Reverse-
  proxies `/s/{server}/*` to each backend; `cache.py`/`ingest.py` mirror the
  backends' read-models into a disposable `fleet-cache.db`, and `fleet.py`
  serves the cross-server `/fleet/*` views from it.

---

## 4. Configuration

Two YAML files, each in its own folder, each carrying a shared `tls` section
(the same server cert — its paths default to the shared `/etc/ncubed/nc-backup/tls`)
plus one service section:

| File | Sections | Read by |
|---|---|---|
| `/etc/ncubed/nc-backup/api/config.yaml` | `tls` + `backup_server` | `nc-backup serve-api`, `nbctl pki` |
| `/etc/ncubed/nc-backup/gateway/config.yaml` | `tls` + `gateway` | `nc-backup serve-gateway` |

**The API's config is stored in the database too.** `history.db` holds the
`backup_server` section (table `config`: one row with the JSON document, a
`version` that counts its changes, and `updated_at`). `tls` is the server's own
and lives in the file only.

- A change over the API is stored and written to the file in one step: when
  the file can't be written, nothing is stored and the request fails.
- At start the file is read. When it differs from what is stored (edited by
  hand, or a new database), it is stored as the next version.
- A file that is gone is written again from the database before it is read. A
  stored config this build rejects stops the start.
- `history.db` is created `0600`, as the config file is: both hold secrets.
- Without a usable database the file stands alone.

`GET /status` reports the stored `config_version`.

Complete field shape:

```yaml
# ---- API file: /etc/ncubed/nc-backup/api/config.yaml ---------------------------
tls: { server_names }   # shared server TLS (at the fixed tls paths, below)
backup_server:          # the API service (runs when `serve-api` starts)
  config:                 # tunable settings edited through the /config API
    system:   { max_workers,
                max_concurrent_backups_per_hypervisor,
                nbd_port_first, nbd_port_last, repository_refresh_seconds,
                inventory_refresh_seconds,
                hypervisor_status_ttl_seconds,
                metrics_enabled, metrics_sample_seconds,
                metrics_fine_retention_days, metrics_retention_days, job_retention_days,
                metrics_max_bytes,
                mount_dir, mount_nbd_first, mount_nbd_last, mount_idle_timeout_seconds }
    backup:   { retention, min_free_percent, misfire_grace_time }
    runner:   { backup_command, restore_command, map_command, virsh_command,
                keyscan_command, start_domain, scratch_dir, discovery_timeout, job_timeout,
                nbd_timeout }
    notifications: { enabled, provider }
    api:      { host, port, expose_commands, rbac: { roles } }
  repositories: { repositories:[{name, dir, max_concurrent}], default_repository }
  clusters: [ { name, hypervisors:[{name, fqdn, uri, nbd_ip, nbd_tls,
                                     max_concurrent_backups}],
                cloudstack: { server, zone, uri, address, nbd_tls,
                              max_concurrent_backups, hosts },
                protection: { mode, exclude, skip_stopped, settings,
                              rules:[{name, match, exclude, settings}] },
                vms:[{uuid, name, disks, type, compress, compress_level,
                      compress_chunk_size, raw, verify,
                      schedule, rotation, retention, threshold, repository}] } ]
  virtual_infrastructure: [ { type: cloudstack, name, url, api_key, secret_key, ca_cert } ]

# ---- gateway file: /etc/ncubed/nc-backup/gateway/config.yaml -------------------
tls: { server_names }   # shared server TLS (same cert as the API)
gateway:                # the gateway (runs when `serve-gateway` starts)
  { host, port, session_secret, session_idle_timeout_minutes, session_max_hours,
    auth: { mode, dev_role, local, oauth }, servers: [{id, label, url}] }
```

**Every path the service owns is fixed** — neither file carries a path setting.
The tree hangs off `NC_BACKUP_ROOT` (default `/etc/ncubed/nc-backup`):

```
<root>/api/config.yaml     API service config
<root>/api/pki/            client CA cert + admin/gateway/metrics client bundles
<root>/api/qemu-ssh/       libvirt ssh identity + known_hosts
<root>/api/qemu-tls/       libvirt client certs (?pkipath=)
<root>/tls/                server.pem, server.key + the server CA (cacert.pem)
<root>/gateway/config.yaml gateway service config
<root>/gateway/mtls/       staged gateway bundle; <id>/ per enrolled server
```

Operational state (job history + logs, metrics DB, gateway sessions, fleet
cache) lives under `NC_BACKUP_STATE_DIR` (default `/var/lib/nc-backup`). A
config carrying a removed path key (`tls.cert/key/cacert`, `system.pki`,
`system.qemu_ssh`, `system.qemu_tls`, `system.state_dir`, `gateway.state_dir`,
`gateway.mtls_dir`, `servers[].cert/key/cacert`) fails to load with an error
naming the key and its fixed location. Bring-your-own certs = place files at
the canonical paths (the generators never overwrite). Deployment choices stay
configurable: `repositories[].dir`, `system.mount_dir`, `runner.scratch_dir`.

A `servers[]` entry is written by `nbctl gateway servers add <enrollment string>`, which
also writes that server's client bundle to
`<root>/gateway/mtls/<id>/{client.pem,client.key,cacert.pem}` (dir 0700, key
0600) — one directory per enrolled server, derived from the id, alongside the
flat bundle `nbctl pki init` stages. The string comes from
`nbctl pki export-gateway` on the backup server. See [docs/web-ui.md](docs/web-ui.md#backup-servers).

`nbctl tls init` issues the server cert both listeners present, from a
throwaway CA, into the fixed tls paths — 10 years by default, matching the CA
(renewal is impossible, so a shorter leaf only forces an earlier replacement).
A gateway browsers reach directly wants `--days 397`: Safari and Chrome reject
server certs valid beyond 398 days even from an imported root. SANs come from `--name`
plus the union of both config files' `tls.server_names`. It is idempotent
(complete material is returned untouched, partial material refused) and
lock-serialized on the tls dir, so containers sharing the tls volume can all
run it. `--force` reissues from a fresh CA — everything trusting the old one
must re-trust, and enrolled gateways re-enroll — but never touches the client
PKI, which is anchored separately under `api/pki/`.

### Reference configs

Two annotated references, `api.config.example.yaml` and
`gateway.config.example.yaml` (repo root).

```yaml
# ---- API file (api.config.example.yaml) -------------------------------------
# ---- shared server TLS ------------------------------------------------------
# The server cert both listeners present (the API adds mandatory mTLS; the
# gateway is server-cert only), at the fixed <root>/tls/ paths. Generated by
# `nbctl tls init` (not the server); the client CA + client bundles are
# separate (`nbctl pki init`, under <root>/api/pki).
tls:
  server_names: []              # extra SANs for the auto-generated server cert

# ---- the backup control-plane API service -----------------------------------
backup_server:
  config:                                       # tunable settings edited via the /config API
    system:
      max_workers: 4                            # max simultaneous backups (default: CPU count)
      max_concurrent_backups_per_hypervisor: 2  # per-hv cap; excess backups queue
      repository_refresh_seconds: 900           # background repository-snapshot interval
      inventory_refresh_seconds: 300            # how often the clusters' VMs and a zone's hosts are read (min 30)
      metrics_enabled: true                     # record trends (repository/resource/summary)
      metrics_sample_seconds: 3                 # one cadence for all metrics (per-job /proc + host CPU/mem)
      metrics_fine_retention_days: 183          # fine resource series (≈6 months)
      metrics_retention_days: 365               # repository usage + backup summaries
      job_retention_days: 1095                  # job rows + logs (≈3 years); 0 = keep forever
      metrics_max_bytes: 2147483648             # metrics.db size cap (2 GiB); 0 = unlimited
    backup:
      retention: { count: 2, unit: months }     # omit → 2 months; null → keep forever
      min_free_percent: 10                      # refuse a backup that would breach this; 0 disables
      misfire_grace_time: 3600                  # seconds a missed scheduled run may still fire (coalesced)
    runner:
      backup_command: virtnbdbackup             # may be a `docker run …` template
      restore_command: virtnbdrestore
      map_command: virtnbdmap                   # maps a chain to /dev/nbdN for file-restore mounts
      virsh_command: virsh                      # discovery + recovery (same privilege)
      keyscan_command: ssh-keyscan              # collects hypervisor SSH host keys
      start_domain: true                        # append --start-domain
      scratch_dir: /var/tmp                     # --scratchdir (fleecing data)
      discovery_timeout: 30                     # seconds per virsh probe
      job_timeout:                              # optional wall-clock ceiling (s) per run
      nbd_timeout: 120                          # --nbd-timeout: seconds a stalled NBD connection may last; 0 = forever
    notifications:
      enabled: false
      # provider: { type: jira_service_management, api_key: "<secret>" }  # GenieKey
    api:
      host: localhost                           # loopback only; "::" = all interfaces
      port: 8443
      expose_commands: true                     # include executed commands in job detail/stream
      rbac:
        roles: {}                               # role→permission overrides; an entry replaces that role's set ("admin" cannot be narrowed)
  repositories:                                 # backup destinations (managed by /repositories, any client)
    repositories:
      - { name: primary, dir: /mnt/backup, max_concurrent: 4 }
    default_repository: primary
  clusters:
    - name: cluster-a
      hypervisors:
        - name: hv101
          fqdn: hv101.example.com
          uri: "qemu+ssh://root@{fqdn}/system"  # {fqdn} substituted; qemu+tls://root@{fqdn}/system also supported (keep ssh user in userinfo)
          nbd_ip: 10.0.0.101                    # optional; backup data network: --nbd-ip and ssh commands, else fqdn / URI host
          nbd_tls: false                        # optional; append --tls to the NBD data channel
          # max_concurrent_backups: 2           # optional per-hv override
      vms:
        - uuid: 550e8400-e29b-41d4-a716-446655440000
          name: FW02                            # informational; refreshed from libvirt
          type: auto                            # auto (full+incremental) | copy
          compress: true
          raw: false                            # also back up raw (non-qcow2) disks: full/copy only
          disks: []                             # target dev names; empty = all
          schedule: "* * 2,15 * *"              # omit → manual only
          rotation: "0 0 1 * *"                 # rotation-period cron; MUST be unset for copy
          retention: { count: 12, unit: rotations }   # optional per-VM override
          # threshold: 1048576                  # optional; min changed bytes for an inc/diff
      protection:                               # optional: which VMs are backed up, and how
        mode: selected                          # selected: VMs in `vms` or matched by a rule | all: every VM seen
        settings: { schedule: "0 2 * * *" }     # the cluster's default; what a rule or VM leaves out is inherited
        rules:
          - name: databases
            match: { name: "db-*" }             # or vms: [<uuid>, …], project: <name>, account: <name>
            settings: { schedule: "0 */6 * * *", retention: { count: 30, unit: days } }
    - name: zone-1                              # a CloudStack zone: hosts and VMs are read from CloudStack
      cloudstack:
        server: cloudstack                      # a `virtual_infrastructure` name
        zone: zone-1                            # the zone's name in CloudStack
        uri: "qemu+ssh://root@{fqdn}/system"    # for every host of the zone
        address: name                           # name | ip: what CloudStack reports that becomes {fqdn}
      protection:
        mode: all
        skip_stopped: true                      # a stopped VM's scheduled run is skipped, not failed
        settings: { schedule: "0 1 * * *" }
        rules:
          - name: scratch
            match: { project: scratch }
            exclude: true                       # not backed up
  virtual_infrastructure:
    - type: cloudstack
      name: cloudstack
      url: https://cloud.example.com/client/api
      api_key: "<key>"                          # of an account with the Read-Only Admin role
      secret_key: "<secret>"

# ---- gateway file (gateway.config.example.yaml) -----------------------------
tls:                                            # same shared server cert as the API
  server_names: []
gateway:
  host: localhost                               # loopback only; "::" = all interfaces
  port: 9443                                    # always HTTPS over the shared tls cert (no plain HTTP)
  session_secret:                               # ≥ 32 chars; unset → generated + written back on first start
  session_idle_timeout_minutes: 30              # idle logout (local+oauth); 0 = never
  session_max_hours: 12                         # absolute session lifetime (1-720)
  auth:
    mode: local                                 # none | local | oauth (default: local)
    dev_role: admin                             # role granted in mode=none (localhost dev only)
    local:
      users:                                    # each user gets a backend role; plaintext hashed on first start
        - { username: admin, password: "<set one>", role: admin }
    # oauth: { issuer, client_id, client_secret, redirect_base, scopes: [openid, email, profile],
    #          groups_claim, group_roles, default_role }
  servers:                                      # backends the gateway reaches over mTLS
    - id: local                                 # bundle derived: <root>/gateway/mtls/local/
      label: "local backup server"
      url: "https://localhost:8443"
  cache:                                        # fleet aggregation cache (fleet-cache.db) → /fleet/*
    enabled: true                               # false = no ingest; /fleet/* serve whatever is cached
    poll_interval_seconds: 60                   # reconcile poll cadence (jobs/backups/audit)
    snapshot_interval_seconds: 300              # slower vm-state/chain snapshot cadence
    backfill_limit: 5000                        # max jobs pulled on first sync per server
    retention_days:                             # unset = keep as long as the origin does
    max_bytes: 536870912                        # size cap (512 MiB); over budget the oldest rows go; 0 = unlimited
    ingest_role: cache                          # least-privilege mirror identity; mirrors jobs+metrics+audit (needs audit.read)
    ingest_user: "nc-backup-gateway (cache)"    # actor label the backend audit records
```

- Writes are **atomic** (`tempfile` + `os.replace` + `fsync`). Section writes
  splice one top-level section and re-validate the whole document.
- `GET /config` redacts secret fields (`redacted_dict`).
- **Runner templates** substitute `{backup_dir}`, `{ssh_dir}`, `{hostname}`,
  `{uuid}`; the standard virtnbdbackup/virtnbdrestore args are appended. Default
  is the bare `virtnbdbackup`/`virtnbdrestore` binary; a docker `run …` template
  works too (wires its own mounts and `--name nc-backup-{uuid}` for cancel).
- **Retention policy** = `{count: int≥1, unit: rotations|days|weeks|months}`.
  Default `{count: 2, unit: months}`. Explicit `null` = keep forever. Effective
  policy = VM override else `backup.retention`.
- `runner.start_domain` defaults **true** (append `--start-domain`).
- `backup.min_free_percent` (default `10`, `0` disables): free space, as a
  percentage of the backup volume, that must remain after this and every
  running/queued backup finishes — enforced by the free-space guard (§6).

---

## 5. Transport & security

### mTLS (mandatory)

- Single HTTPS listener (`api.host`/`api.port`, default `:8443`) with
  `ssl_cert_reqs=CERT_REQUIRED`. Unauthenticated connections are rejected at the
  TLS handshake.
- **TLS 1.3 only**: the API and gateway listeners and every client of the API
  (gateway, `nbctl`) refuse older versions.
- **Responses are gzip-compressed** by both services for a client that accepts
  it, from 1 KiB up: JSON, text and the web UI's files. Event streams and file
  downloads are sent as they are, and so is `POST /config/secret`. The gateway
  passes on what a backup server already compressed.
- **Certificates are generated by the CLI, not the server**, by two independent
  commands with two independent trust anchors (both idempotent — existing files
  are never overwritten; both CA keys sign once and are never written).
  `nbctl tls init` mints the server cert (CN = the first name; SANs = `--name` +
  both configs' `tls.server_names` + hostname + loopback) plus the CA that
  signed it, into `<root>/tls` — what clients and browsers verify the server
  against. The CA and server cert use **ECDSA P-256** — browsers reject Ed25519
  for TLS server certs, and the server cert is browser-facing (the web UI).
  `nbctl pki init` mints the client CA and **exactly three client certs with
  fixed common names**: `admin` (`nc-backup-admin`), `gateway`
  (`nc-backup-gateway`), and `metrics` (`nc-backup-metrics`, the scrape
  identity), into the fixed `<root>/api/pki` — the client CA is the listener's
  `ssl_ca_certs`, and nothing else trusts it. Client certs stay **Ed25519** (no
  `keyEncipherment` usage — RFC 8410; the `gateway` key doubles as the
  user-assertion signing key). `pki init` also stages the `gateway` bundle into
  the gateway dir. Keys `0600`, dirs `0700`. The **server generates nothing**
  and refuses to start if material is absent (pointing to the right command);
  in Docker, set `NC_BACKUP_INIT_CERTS=1` to run both from the entrypoint
  before serving.

### Permissions & roles (`auth/security.py`, `auth/rbac.py`)

Authorization is **permission-based**. A *permission* is the atomic unit each
route requires; a *role* is a named permission set. `resolve_identity` runs on
every route (the app-wide dependency) and yields a `CallerIdentity`
(user/role/permissions/mechanism); `require_perm(<permission>)` gates a route on
one permission. `all.read` is the baseline for every router except
`/api/v1/metrics/*`, which is gated by `metrics.read`; so a role that can use
the rest of the API includes `all.read`, and a role that can scrape metrics
includes `metrics.read`.

Built-in roles (`rbac.BUILTIN_ROLES`, overridable via `api.rbac.roles`):

- **viewer** — `all.read` + `metrics.read`.
- **operator** — viewer + `backup.run` (backup + verify), `restore.run`,
  `mount.run`, `job.cancel`, `catalog.delete`, `inventory.write`,
  `hostkey.scan`.
- **admin** — every permission (adds `catalog.purge`, `config.admin`,
  `hostkey.trust`, `audit.read`). An `api.rbac.roles` entry may **not** narrow
  it: config validation rejects one that drops any permission, because the
  gateway gates its own admin UI on the built-in preset rather than on a
  backend's config, so a narrowed `admin` would admit a user to that UI and then
  have the backend 403 their calls. Use a differently-named role instead.
- **metrics** — `metrics.read` only (the `/api/v1/metrics/*` router, incl. the
  Prometheus scrape endpoint) and nothing else.

Identity → permissions resolution order (fail closed). Each identity's role is
**fixed by its cert** (or, for the gateway, carried in a signed assertion) — there is
no configurable cert→role table:

1. **In-process** (no listener, e.g. Starlette `TestClient`) → **403**; tests
   opt in to a superuser with `security.trust_in_process`.
2. No unambiguous cert identity → **403**. A client cert must carry exactly one
   CN and no SANs, the shape `nbctl pki` issues; the CN is the identity.
3. **`admin` cert** (`nc-backup-admin`) → superuser (all permissions); the user
   assertion header is never read for it (break-glass).
4. **`gateway` cert** (`nc-backup-gateway`) → the role named in a valid signed
   user assertion (§Web UI authentication). A `gateway` cert presenting **no
   valid assertion is rejected (403)** — there is no read-only fallback.
5. **`metrics` cert** (`nc-backup-metrics`) → the `metrics` role; any assertion
   header is ignored.
6. Otherwise → **403**.

An unknown/expired/malformed assertion, or a role not defined on the backend, is
**403** — never a silent downgrade to a lesser role.

### Permission per action

Every config write (`PATCH`/`PUT` on `/config` and `/config/{section}`) needs
`config.admin`; any `all.read` caller may view the config, secrets redacted.
`config.write` exists in the permission vocabulary but grants nothing — it is
kept only so an `api.rbac.roles` override naming it still validates (and then
fails closed). Other notable gates:
`inventory.write` for all clusters/hypervisors/vms/virtual-infrastructure
mutations; `config.admin` for repository writes (an `inventory.write` caller
still names an existing repository in a VM's or a rule's settings);
`catalog.delete` for deleting a chain (and `cleanup?force=true`), `catalog.purge`
for deleting a VM's **last** chain or pruning an orphan; `hostkey.scan` to scan,
`hostkey.trust` to confirm/reject; `audit.read` for `GET /audit`.

A stored secret leaves the server through exactly one endpoint:
`POST /api/v1/config/secret` (`config.admin`) takes
`{"path": "<dotted config path>"}`, refuses any path not in the declared secret
set (`secret_field_paths`, today `notifications.provider.api_key`), 404s when
the field is declared but unset, answers `Cache-Control: no-store`, and writes a
`config.secret.reveal` audit row naming the path (never the value). Every other
response — including validation errors — carries secrets redacted or not at all.

`GET /api/v1/status` (needs `all.read` — the `metrics` identity cannot read
service internals) advertises the caller's identity to the UI:
`caller = {user, role, permissions[], mechanism}`. For a `config.admin` caller it
also reports the three fixed client identities under
`listeners.client_identities` = {admin, gateway, metrics}. The web UI caches
these per server and gates controls, so a caller rarely hits a surprise 403 (the
backend still enforces).

### Audit log

Mutating actions are recorded to the `audit` table in `history.db`
(`ts, actor, mechanism, action, target, detail`) — config edits, inventory
writes (`inventory.cluster|hypervisor|vm|repository.*`, including deletes), chain
delete/purge/cleanup, host-key confirm/reject, job cancel, job starts
(`job.backup|restore|verify.start`), and file-restore mount access
(`mount.open|download|close` — the paths that expose backup contents; per-directory
`ls` inside an open mount is not separately recorded, as the `open` already marks
that the caller accessed the chain). A config edit's `detail` lists the changed
field paths (names only, never values, so secrets can't leak); a job cancel's
names the job's kind and VM. Jobs also carry the acting identity in their
`requested_by` field; scheduled runs record `"scheduler"`. `GET /api/v1/audit`
(needs `audit.read`) reads it back with
`actor`/`action`/`category`/`since`/`limit` filters (`actor` is a
case-insensitive substring match, `action` exact, `category` matches the
action's dotted prefix: `config` → `config.*`); `GET /api/v1/audit/stream` (same
permission) is an SSE of rows as they are appended. Surfaced in the web UI's Audit
page (per-category tabs + an All tab, same filters; nav shown only to
`audit.read` holders) and via `nbctl audit`. Audit is operational history —
losing `history.db` never affects backups (§14).

### Client certs (fixed set, minted by `pki init`)

There is **no server issuance endpoint** and **no arbitrary client-cert
minting** — the server holds no CA key. The API accepts exactly the three
fixed-CN client certs that `nbctl pki init` mints from the client CA in
`<root>/api/pki`: `admin` (`nc-backup-admin`), `gateway` (`nc-backup-gateway`),
and `metrics` (`nc-backup-metrics`). An identity's role is fixed by its cert;
there is no CN→role allow-list to configure.

The client CA key is never written to disk, so the PKI is immutable: there is
no renewal, reissue or per-leaf rotation. Bootstrap is therefore all-or-nothing
— a complete PKI is a no-op, an absent one is generated whole, and a *partial*
one is refused, because the missing pieces can't be recreated to match the
surviving CA. The server cert is anchored separately (`nbctl tls init`), so
replacing it never touches the client PKI.

#### Revoking a host's certificates

There is no CRL and no OCSP. Each host runs its own CAs, so the blast radius is
that one host; revoking client identities means replacing the whole client PKI:

1. Clear `<root>/api/pki`, then re-run `nbctl pki init`.
2. `nbctl gateway servers rm <id>` on each enrolled gateway. This must come
   first: `enroll.check_duplicate` rejects a host already configured by id, URL
   or CA fingerprint.
3. `nbctl pki export-gateway` on the host, then `nbctl gateway servers add
   <token>` on each gateway.

Revoking the server cert is `nbctl tls init --force` (a fresh server CA):
re-trust it in browsers/`--cacert` users and re-enroll gateways (steps 2-3) —
the enrollment bundle pins the server CA.

### SSH host-key trust (`hypervisor/hostkeys.py`)

Hypervisors are reached over `qemu+ssh://`; every connection verifies the host
against `<root>/api/qemu-ssh/known_hosts`. Commands run directly on a hypervisor
(`hypervisor/remote.py`) use the same store, also for `qemu+tls://` hosts (ssh port 22, the
URI's user). They go to the hypervisor's `nbd_ip` when it has one, else the URI's
host, so backup data takes the NBD network for every engine. `scan` covers every
ssh host of a hypervisor: libvirt's and the one commands run on.
Trust is **review-then-confirm**:

- `scan` runs `ssh-keyscan` and classifies each key as trusted / **new** /
  **changed** (same host+type, different key — possible MITM). New/changed keys
  land in a pending store (`known_hosts.pending.json`), never trusted
  automatically.
- `confirm` writes to `known_hosts` (a *changed* key also removes the stale one);
  `reject` drops without trusting.
- `augment_uri` adds `known_hosts=` (and `keyfile=` when a key exists) to every
  `*+ssh` URI; explicit operator params win, and a caller-supplied `no_verify` is
  stripped. libvirt's `ssh` transport passes `keyfile=` to the `ssh` client but
  not `known_hosts=` (only its `libssh`/`libssh2` transports read that), so
  virsh checks the service user's `~/.ssh/known_hosts` and
  `/etc/ssh/ssh_known_hosts`. virtnbdbackup's paramiko session reads
  `~/.ssh/known_hosts` too. The Docker entrypoint links `~/.ssh/known_hosts` to
  the managed `known_hosts` unless a real file is already there; with the link,
  every connection checks the managed store.
- `hypervisor/remote.py`'s ssh calls (`rbd`, `qemu-img`, VM state files) pass
  the managed file as `UserKnownHostsFile` with `StrictHostKeyChecking=yes` and
  `BatchMode=yes`; `/etc/ssh/ssh_known_hosts` is read as well.
- **One ssh connection per host** serves those calls (`ControlMaster`, socket
  in `<state dir>/ssh-mux`, mode `0700`): a call takes a session on it instead
  of logging in, and it closes after 60 idle seconds. An `rbd export-diff` or
  `import-diff` stream logs in for itself, so image data shares no connection.
  The service's ssh puts AES-GCM first (`Ciphers=^aes256-gcm@openssh.com,
  aes128-gcm@openssh.com`): with AES instructions it takes half the CPU of
  ssh's default ChaCha20-Poly1305, which the host may still choose.
  When the host allows no further session (sshd `MaxSessions`, 10 by default),
  ssh logs in for that call. No other ssh of the service uses that directory,
  so a shared connection is one checked against the managed `known_hosts`.
- **libvirt's ssh** (`virsh` over `qemu+ssh://`) shares a connection per host
  through the service user's `~/.ssh/config`, which the Docker entrypoint
  writes unless the operator has one (first line `# written by nc-backup`):
  `ControlMaster auto`, `ControlPath ~/.ssh/mux-%C`, `ControlPersist 60` for
  `Host *`. A package install needs the same file for the same effect.
- A Ceph RBD backup or restore is refused before its first command when the
  managed `known_hosts` has no key for the hypervisor's ssh host
  (`untrusted_login`), naming the host.
- Scans run when a hypervisor is added or changed,
  when a CloudStack zone reports a new host, from `nbctl hostkeys scan`, and
  from a cluster's **Scan host keys** button on the web UI's Virtual
  infrastructure page.

### SSH authentication for the data path

The libvirt/virsh connection uses the URI's `keyfile=`, but virtnbdbackup's own
SSH (paramiko) session ignores it — so nc-backup also passes
**`--ssh-private-key`** (auto-resolved from `<root>/api/qemu-ssh` as
`id_ed25519`/`id_ecdsa`/`id_rsa`) for `*+ssh` backups and restores.

`nbctl ssh-key init` generates `id_ed25519` (+ `.pub`, key `0600`, dir `0700`)
when that dir holds none of the three; an existing key is never replaced. The
image's entrypoint runs it in `api`/`both` mode before serving.
`GET /ssh-key` (`nbctl ssh-key show`, **SSH key** on the backup server's
Overview in the web UI) returns the public key, derived from the private key, to
add to root's `authorized_keys` on each hypervisor.

For `qemu+tls://` connections, `resolve_uri` always appends
`?pkipath=<root>/api/qemu-tls` — the
same augmentation as `known_hosts=` for `*+ssh`, applied to every discovery,
backup, restore and recovery URI (virsh + virtnbdbackup both read the client
certs from there). Populate that dir with `clientcert.pem`/`clientkey.pem`/
`cacert.pem` (on CloudStack, from `issueCertificate` for a CSR; see below).
An explicit `pkipath` in the operator's `uri` wins, but a caller-supplied
`no_verify` is stripped so TLS peer verification is always on.

With `nbd_tls`, the NBD data channel is TLS too: the hypervisor's qemu (and
virtnbdrestore's `qemu-nbd`) serve it with the certificate in `/etc/pki/qemu`
(`ca-cert.pem`, `server-cert.pem`, `server-key.pem`; libvirt's default), and
virtnbdbackup's client, libnbd, presents the same client certificate: as root
it reads only `/etc/pki/libnbd`, which the image links to `<root>/api/qemu-tls`.
The server certificate must name the address NBD connects to (`nbd_ip`, else
`fqdn`).

For `*+ssh` and `*+tls` hypervisors virtnbdbackup also opens its own ssh
session, to the hostname libvirt reports (`virsh hostname`), not the URI's
host: that name must resolve on the backup server. Its paramiko session takes
root's `known_hosts` and accepts a host key it does not know.

On a CloudStack KVM host everything above comes from CloudStack's CA:
- `/etc/pki/qemu` is a link to `/etc/pki/libvirt-vnc`, where the agent keeps the
  host's certificate under qemu's names, so it follows CloudStack's renewals.
- nc-backup's client certificate is issued by `issueCertificate` for a CSR, so
  its key stays on the backup server; libvirtd accepts any certificate of
  CloudStack's CA (`auth_tls = "none"`, no `tls_allowed_dn_list`).
- The agent's setup masks libvirt's sockets and sets `libvirtd_opts='-l'`,
  which Ubuntu's libvirtd unit does not read: the host needs
  `LIBVIRTD_ARGS="--listen"` in `/etc/default/libvirtd` for libvirtd to listen
  on 16514.

### Web UI authentication

The gateway (`serve-gateway`) authenticates browser users separately from the
API's mTLS — the gateway holds the `gateway` client cert (the
`gateway.pem`/`.key` bundle by default, from `gateway.servers`, defaulting under
`/etc/ncubed/nc-backup/gateway/mtls`) and proxies to the backup API on the user's
behalf. Config: `gateway.auth = {mode, local, oauth}` with
`mode ∈ none | local | oauth` (default `local`). `mode: local` without any
configured users rejects every login (fail closed) until `auth.local.users`
is set; validation rejects `mode: oauth` without an `oauth` block.

The gateway presents the same `gateway` cert for every browser user, but conveys
each user's **role** to the backend as a signed assertion (below), so per-user
RBAC is enforced at the API. A user's role comes from the login: a local user's
configured `role`, or an OIDC group mapped to a role.

| Mode | Behaviour |
|---|---|
| `none` | No login; every request is treated as authenticated with `auth.dev_role` (default `admin`; dev only). Enforced loopback-only — the gateway 401s `none`-mode requests from any non-loopback peer, whatever the bind address. |
| `local` | A users list: `local.users = [{username, password, role}, …]`. |
| `oauth` | OpenID Connect: `oauth = {issuer, client_id, client_secret, redirect_base, scopes, groups_claim, group_roles, default_role}`. `issuer` and `redirect_base` must be `https`, and `scopes` must include `openid`. Discovery (`{issuer}/.well-known/openid-configuration`) must report exactly the configured `issuer` and only `https` endpoints, or sign-in is refused. The code flow uses PKCE (`S256`). Sign-in requires an ID token that authlib validates (signature, `exp`, nonce) with `iss` equal to the issuer, `aud` containing `client_id` and a non-empty `sub`, and a token response with an expiry; anything else is a 401, audited as `login.failure`. The session is keyed to that `sub`. The UI shows the user's `email` unless the ID token marks it unverified, else the `sub`; audit rows and user assertions to the backends name them `<email> (sub <sub>)` (or just the `sub`), so an entry stays unambiguous if an email is reassigned. The gateway's access log shows `/auth/callback` without its query (authorization code, state). The user's groups (from `groups_claim`) map to a role via `group_roles` (first declared match wins); no match → `default_role`, or login is **denied** when it is null (fail closed). Any `local.users` are **break-glass** accounts: they sign in with a password, for when the IdP is unreachable. |

**IdP outage.** In `oauth` mode a session never outlives its access token
without a successful refresh. When a refresh fails because the IdP is
unreachable (network error or 5xx), it is retried every 15 s while the access
token is still valid; once the token has expired, a failed refresh ends the
session (audited as `session.revoked`). An IdP rejection (e.g. `invalid_grant`)
ends the session at once. `GET /auth/login` and `/auth/callback`
answer **503** when the IdP is unreachable, pointing to the break-glass login.
Break-glass logins are logged at WARNING and audited with mechanism
`breakglass`.

**User assertion (gateway → backend).** On each proxied request the gateway
attaches header `x-ncb-user-assertion`: a compact JWS, `alg` pinned to `Ed25519`
(RFC 9864), signed with the server's `gateway` **private key** (the same key that
is its mTLS client identity). Claims: `sub` (user), `role`, `aud`
= `nc-backup-api`, `server` (the hostname the gateway TLS-verified the backend
as, from the `gateway.servers` URL), `iat`, `exp` = iat+120s. The
backend (`verify_assertion`) verifies the signature against the public key of the
**TLS peer certificate the request arrived on** (channel binding), requires
`server` to name one of its **own TLS cert's names** (CN/SANs — so an assertion
minted for one backend is rejected by every other), and honors the
assertion **only** when that peer identity is `gateway`; from any other peer the
header is ignored, and the gateway always strips a browser-supplied one. Claims
are validated with 30 s leeway. Any inbound assertion header is stripped and
re-minted by the gateway. The backend checks an SSE stream's assertion once at
open; the gateway closes a proxied or fleet stream once the session behind it
ends or changes role (checked about every 15 s).

The `gateway` key can assert any role, `admin` included, to every backend that
enrolled it: protect and rotate it like an admin credential. Backend URLs in
`gateway.servers` must be `https`.

**Session.** Server-side: each sign-in is a row in the gateway's SQLite store
(`{state_dir}/gateway.db`) holding the user, role, mechanism, sign-in time and
last activity, plus for `oauth` the `sub`, the refresh token and the access
token's expiry. The cookie (Starlette `SessionMiddleware`, `same_site=lax`,
`https_only=true`, signed with `gateway.session_secret`, at least 32
characters) carries only the row's opaque id, fresh at every sign-in. The row
is authoritative on every request; logout deletes it, so every copy of the
cookie stops working at once. If `session_secret` is unset, one is generated
and written back to the config on first start. A `local` session also ends
when its account's password, role or the auth mode changes; an `oauth` session
when `issuer`, `client_id`, `groups_claim`, `group_roles` or `default_role`
changes: the restart that applies the change deletes those sessions, so
restoring the old settings later doesn't revive them. Ending a session, logout
included, removes only its id from the cookie, so a sign-in in progress in
another tab (authlib's state, nonce and PKCE verifier, also in the cookie)
survives.

**Absolute lifetime.** `gateway.session_max_hours` (default 12, 1-720) ends
every session that long after sign-in, however active.

**Idle timeout.** `gateway.session_idle_timeout_minutes` (default 30, 0
disables) expires a session after that many minutes without a request. It is
*sliding* — each authenticated request resets the clock (stored at most every
15 s, so a session may end up to 15 s late, never early) —
and applies to both `local` and `oauth` sessions (`none` has no session). For
`oauth`, the gateway **silently refreshes** the IdP access token shortly before
it expires (using the server-side refresh token), so an active session is no
longer cut off at the access token's lifetime; a rejected refresh (revoked/
expired) clears the session. Every refresh must return a valid ID token for the
same `sub`, and the role is re-mapped from its groups, so a group removal at the
IdP reaches live sessions at their next refresh. A refresh without an ID token,
with a different `sub`, or whose groups no longer map to a role ends the session
(audited as `session.revoked`). **Provider requirement:** OIDC Core lets a
refresh response omit the ID token; with a provider that does, users sign in
again whenever their access token expires. The SPA also pings `/auth/me` on real user activity
so genuine presence — not just backend traffic — resets the idle clock. On expiry
the session is cleared and the next request gets **401** — the SPA maps that to
the login screen. (Getting a refresh token requires the `offline_access` scope,
included in `auth.oauth.scopes` by default.) Refreshes are serialized per
session, so concurrent requests of one session never spend a rotating refresh
token twice.
A refresh without a token expiry ends the session.

**Local passwords.** Each `local.users[]` password is stored as
`pbkdf2_sha256$iterations$salt$hash` (PBKDF2-HMAC-SHA256, 200 000 iterations,
16-byte salt). A plaintext password in the config is accepted and **hashed in
place on first `serve-gateway` startup**. An empty password, or an example one
(`changeme`, `password`, `admin`), is a config error; a stored hash of `changeme`
stops `serve-gateway` at startup. Verification is constant-time (an unknown
username is checked against a dummy hash, so it can't be distinguished by
timing) and accepts either a hash or plaintext. After 3 failed logins for a
username from one source, further attempts get **429** with `Retry-After`,
doubling from 1 s up to 30 s; the count resets on success or after 15 minutes
without a failure. There is no lockout.

**Endpoints** (served by the gateway, not the backup API):

| Method & path | Purpose |
|---|---|
| `GET /health` | gateway liveness, unauthenticated: `{"status":"ok"}`. Nothing about the session or the backends (that is `/fleet/servers`) |
| `GET /auth/me` | current user + `role` + `mode` + this gateway's `version` (the UI's footer build tag) + configured `servers`; 401 if not authenticated, with `mode` and `breakglass` (whether break-glass users exist) |
| `POST /auth/login` | `{username, password}` → sets the session with the user's role (401 on bad creds, 429 while backing off, 413 for a body over 16 KiB). In `oauth` mode this is the break-glass login. |
| `GET /auth/login` | `oauth`: redirects to the provider (503 if the IdP is unreachable). |
| `GET /auth/callback` | OIDC redirect target; exchanges the code, sets `user` (`email`/`sub`) + the group-mapped `role` (401 if no group maps and no `default_role`; 503 if the IdP is unreachable). |
| `GET /audit` (proxied) | the backend audit log; needs `audit.read` |
| `GET /auth/audit` | gateway sign-in log (login success/failure, logout, session revocation, role assignment); **admin** session only |
| `POST /auth/logout` | clears the session |
| `GET /ui/schema` | `AppConfig` JSON Schema (drives the config forms) |
| `POST /gateway/cron` | `{items: [{expr, kind?, after?, count?, prev?}]}` (≤ 500 items, `expr` ≤ 1024 characters, body ≤ 640 KiB) → per item `{error}` or `{short, description, next, prev?, picker}`; a bad item is its own `{error}`: the web UI's cron checks, run times and labels, from `nc_backup.cron` with the validators and croniter the backup servers schedule with; the browser has no cron parser. Any session, same-origin |
| `GET|…/s/{server}/api/{path}` | reverse-proxy to the selected backend API over mTLS (prefix stripped); mutating methods require a same-origin `Origin` header (CSRF) |
| `GET /s/{server}/openapi.json` | proxy to the backend's OpenAPI schema |
| `GET /s/{server}/docs` | API reference for that backend (vendored ReDoc rendering the proxied schema; linked from the user menu) |
| `GET /fleet/servers` | per-server freshness + ingest liveness (drives the connected/cached badge) |
| `GET /fleet/jobs` | jobs across all servers, keyset-paginated (`servers`,`kind`,`status`,`limit`,`cursor`); needs `all.read` |
| `GET /fleet/vms` | per-VM protection state across all servers; needs `all.read` |
| `GET /fleet/vms/page?q=&offset=&limit=` | the protected VMs across all servers by name, a page at a time (`limit` ≤ 1000, default 100): each backend's `GET /vms` rows up to the page's end, merged, each row with its `server_id`; `total` over all servers and `errors` for the servers that gave none. Only the first 5000 VMs are paged (400 beyond: search). **Live fan-out** (same sharing as `/fleet/clusters`); needs `all.read` |
| `GET /fleet/clusters` | cluster inventory across all servers, **live fan-out** (shared ~10s, invalidated on writes through the proxy); needs `all.read` |
| `GET /fleet/inventory` | the clusters as they are backed up across all servers, their VMs counted, not listed (each backend's `GET /inventory?vms=false`), **live fan-out** (same sharing); needs `all.read` |
| `GET /fleet/repositories` | repository list + usage across all servers, **live fan-out** (same sharing); needs `all.read` |
| `GET /fleet/orphans` | orphaned backups across all servers, **live fan-out** (same sharing); needs `all.read` |
| `GET /fleet/schedules` | recurring + pending one-off schedules across all servers (snapshot-mirrored; a server's job events trigger an immediate re-pull); needs `all.read` |
| `GET /fleet/config` | settings drift across servers: one row per fleet-settable path, projected from the redacted per-server config (secrets reported set/not-set, never compared); needs `config.admin` |
| `POST /fleet/config` | fleet-wide settings write: a closed allowlist model (notifications, retention, tunables — `api`, `runner.*_command`, paths, TLS and inventory are unreachable), validated on every scoped server before one PATCH per server, then verified by re-read. Explicit `?servers=` required; same-origin + `application/json` only; refused under `auth.mode=none`; nulls rejected; one write in flight per gateway; 200 all-verified / 207 partial / 409 aborted-nothing-written; gateway audit row records paths + per-server outcomes, never values; needs `config.admin` |
| `GET /fleet/audit` | audit rows across all servers (`servers`,`actions`,`limit`); needs `audit.read` |
| `GET /fleet/metrics/backups` | backup-performance samples across servers (each carries `server_id`; duration/throughput/sizes); needs `metrics.read` |
| `GET /fleet/metrics/success` | per-server backup success counts bucketed over time (`bucket`,`since`); needs `metrics.read` |
| `GET /fleet/metrics/host` | host+service samples across servers, **live fan-out** (shared across viewers ~10s); tagged `server_id`; needs `metrics.read` |
| `GET /fleet/metrics/repositories` | every repository's usage series + latest + forecast across servers, **live fan-out** (shared ~10s); needs `metrics.read` |
| `GET /fleet/jobs/stream` | aggregate SSE of job lifecycle events across servers (`servers` scope); each frame `{server_id, job}`; needs `all.read` |
| `GET /fleet/audit/stream` | aggregate SSE of audit rows across servers (`servers` scope); each frame `{server_id, row}`; needs `audit.read` |
| `GET /fleet/metrics/stream` | SSE relay of each backend's `/metrics/stream` (on-demand, refcounted); each frame `{server_id, type, data}`; needs `metrics.read` |

All `/ui/*`, `/s/*`, and `/fleet/*` routes require an authenticated session (or
`mode: none` from a loopback peer — the gateway 401s `none`-mode requests from
any non-loopback address); unauthenticated requests get **401** `{"detail": …}`.
`gateway.servers` lists
the backends the gateway can reach (`{id, label, url, cert, key, cacert,
default}`); the failed-login source address is logged.

**Fleet aggregation cache.** The `/fleet/*` views are served from a local,
disposable SQLite mirror (`fleet-cache.db`, kept in its own file so wiping it
never drops OAuth sessions). A background ingest task fills it per server —
reconcile poll for jobs/backup-summaries/audit/schedules + a slower
vm-state/chain snapshot, plus `/jobs/stream` and `/audit/stream` for live
upserts (a backup job event also re-pulls that server's schedules, so a one-off
firing is visible immediately) — as the
least-privilege `cache` role. Those live upserts are also fanned out through an
in-process broker to the aggregate SSE endpoints (`/fleet/{jobs,audit}/stream`),
so a browser in "all servers" scope updates from every backend at once (a slow
subscriber has events dropped rather than stalling ingest; the reconcile poll
backfills). Each `/fleet/*` payload carries per-server `as_of`
(the last successful reconcile time), so the UI renders "live / cached · as of …"
and stays readable when a backend is unreachable. Nothing here is authoritative;
losing the file costs only aggregate-view speed until the next reconcile.
An unavailable metrics endpoint leaves audit, schedule and job polling active.
The gateway follows `next_cursor` through the job, summary and audit pages
before advancing each watermark.
Permissions are resolved against the built-in role presets, fail-closed: a
custom (non-built-in) session role is denied the aggregate views and falls back
to per-server proxy reads (which the backend still authorizes).

**Host + repository metrics are not mirrored** — only backup-level series are.
Those are high-frequency and owned by each backend, so the cross-server Metrics
page is served by **live fan-out** (`/fleet/metrics/{host,repositories}` — one
call per server, fail-soft per server). Identical fan-outs are **shared**:
concurrent requests collapse to one upstream sweep and the result is reused for
~10s (`since`/`until` are time-bucketed in the share key), so N open viewers
cost one sweep per window, not N. The cross-server Clusters, Repositories and
Orphans inventories (`/fleet/{clusters,inventory,repositories,orphans}`) use the same shared fan-out —
config-derived state is never mirrored, and the proxy invalidates the shared
results after any mutating backend call so a post-edit read is never stale.
Charts are seeded from that, then kept live
by an **on-demand SSE relay** (`/fleet/metrics/stream`) that multiplexes each
backend's own `/metrics/stream` and holds an upstream connection only while a
browser is watching (reference-counted; zero when idle, authenticated as a
least-privilege `metrics` identity). Nothing is stored.

---

## 6. Jobs & concurrency

- **One job per VM.** A per-UUID mutex makes backup, manual full/inc, restore,
  and verify mutually exclusive for a VM. Scheduler records a **`skipped`** job
  for a busy VM. Manual API calls get **409** with code `vm_busy` and the job
  ID in `running_job`, or `"pending"` while a restore or verification is being
  prepared and has no job ID yet.
  Chain deletion, forced cleanup, pruning and removal of configured VMs
  reserve each affected UUID through the disk operation. A conflict with
  catalog maintenance reports the reason and a null `running_job`.
- Concurrency across VMs is bounded by `system.max_workers` (default CPU count).
- **Submit, then plan:** a backup request only records a `queued` job and
  returns; nothing on a hypervisor is asked first. The job then plans itself:
  it locates its VM, lists the disks, picks the engine, the chain and the
  level, and estimates the size (`job.planned`; until then its `level` is the
  one asked for, or the VM's type). At most 8 jobs plan at a time, as each
  logs in to its cluster's hosts; the rest of a shared cron minute or of a
  batch wait their turn and can be cancelled while they do. A job that cannot
  be planned (no repository, VM not found, disks that can't be backed up) ends
  `failed` with `failed to start: …` and alerts like any failure, but neither
  runs recovery nor counts against the chain: the next backup continues it if
  the previous one could.
- **Queued backups survive a restart:** at startup every backup still `queued`
  is taken up again under its id, at the level it was asked for. One whose VM
  is no longer configured ends `interrupted`.
- **Per-hypervisor cap:** at most `system.max_concurrent_backups_per_hypervisor` backups
  (default **2**) run at once on any one hypervisor; a per-hypervisor
  `max_concurrent_backups` overrides it. Excess backups **queue** (stay `queued`,
  not skipped). Implemented as a per-hypervisor gate acquired
  *before* the global `max_workers` slot, so a backup waiting for a busy
  hypervisor doesn't hold a worker slot and starve other hypervisors. Applies to
  backups only (verify is local; restore is unaffected).
- **Limits are read live:** `max_workers`, the per-hypervisor cap and a
  repository's `max_concurrent` are read from the config whenever a job asks
  for a slot or gives one back. A raised limit lets waiting jobs in at once; a
  lowered one holds as running jobs finish. No job is stopped for it.
- **NBD port:** each running backup/restore gets one TCP port from
  `system.nbd_port_first`..`nbd_port_last` (default **20000-20099**), freed on
  completion. The port is opened by qemu *on the hypervisor*, so immediately
  before launch — not at submit, which for a queued job can be hours earlier —
  the reserved port is probed with a connect to `nbd_ip:port`; if something
  answers, the job moves to the next port that is free both in this process and
  on the hypervisor. A port that neither accepts nor refuses (filtered) counts as
  free, so a firewall can't exhaust the range. A collision that still slips
  through (the port was taken between probe and qemu's bind) is classified
  `nbd-port-in-use` and retried once on a freshly probed port. The whole range
  must be reachable from the backup server.
- Runs execute as `subprocess` off the event loop, each in its own process group
  (`start_new_session=True`) so it is addressable for cancellation.
- Job **states:** `queued` → `running` → `succeeded` | `failed` | `cancelled` |
  `skipped`; `cancelling` is transient; `interrupted` is set for jobs found
  active at boot after a crash, queued backups aside.
  A mount goes `mapping` → `ready` → `closed`, or `failed`. `GET /jobs` filters
  on these values and on the kinds `backup`, `restore`, `verify` and `mount`;
  any other value is a 422.
- **`skipped`** (a clean no-op, not a failure — no alert, no recovery, chain
  untouched, and the previous run isn't treated as broken): a scheduled backup
  for a VM that already has a running job, or an increment below the VM's
  `threshold` (virtnbdbackup exits 0 without writing; detected from its
  "skipping backup" log record).
- Optional `runner.job_timeout` (seconds) bounds a run; on expiry it is torn down
  via the normal cancellation path and marked `failed`.
- `runner.nbd_timeout` (seconds, default 120, `0` = wait forever) is passed as
  `--nbd-timeout` to every backup and restore (at most 2147483: in
  milliseconds it must fit a C int). Over TCP, virtnbdbackup sets TCP
  keepalive and a user timeout on its NBD connection, so a connection whose
  network path is gone fails the run (class `nbd-connection-lost`) instead of
  blocking it. It does not catch a hypervisor that still answers TCP but
  serves no data; `job_timeout` bounds that.

### Free-space guard (backups)

At **start time** (worker slot acquired, before launch) a backup is refused when
`free − Σ(reservations) < backup.min_free_percent%` of the volume total, so it
**fails immediately** with a clear reason and alerts. Each backup's size is
estimated at **submit** time — `virtnbdbackup --printonly` for inc/diff, summed
disk sizes (`virsh domblkinfo`, Allocation→Capacity) for full/copy — and held as
a reservation (released when terminal). The sum covers this job plus every other
running/queued backup, so concurrent backups can't collectively overrun the
floor. Estimation is best-effort (a failure reserves 0). `min_free_percent: 0`
disables the guard (and skips estimation).

### Post-backup verify

Every successful backup is verified in the **same job** as a second `verify`
phase (`virtnbdrestore -o verify` on the just-written chain — local, no
hypervisor/NBD): shares the slot, per-VM lock, log and stream. The job stays
**`running`** through verify — `succeeded` is set only after verify passes, so
the status never reads success while verify is still in progress. A failed
verify marks the job **`failed`**
and alerts, but **keeps the chain and skips hypervisor recovery** (the backup
tool exited cleanly — nothing to undo). A `skipped` (threshold) backup writes
nothing new and is **not** verified. A VM with **`verify: false`** skips the
phase entirely: the job succeeds once the backup itself finishes and `vm_state`
last-verify is not updated (no verify ran). Verify is also available on demand
for any chain (§9).

### Ceph RBD backups (`jobs/rbd.py`)

`submit_backup` lists the VM's disks. All Ceph RBD → the RBD engine; none →
virtnbdbackup; a VM with both, or an RBD disk with an unsafe name or no libvirt
secret, is refused (400) whatever `disks` selects. The same check runs when a
VM is added or updated (a VM no hypervisor defines right now is not checked),
and `GET /vms/{uuid}/location` reports the `engine`. A job record carries the
`engine` (`virtnbd` | `rbd`) of its backup, or of the chain its restore or
verify reads. `raw` is
refused for a Ceph RBD VM; `compress` applies to it (zstd). Every `rbd` and `virsh` call runs on the VM's
hypervisor (`rbd` through the wrapper script in `ceph/rbd.py`: the cephx key is read
from the libvirt secret into a 0600 file under `/run` and never leaves the
host).

One run, restore point `N` of chain `<chain>`:

1. **Threshold** (incremental with `threshold`): `rbd diff --from-snap` summed
   over the disks; below it the job ends `skipped`.
2. **Clear** leftover `ncbackup-*` snapshots on every image, except the
   incremental's parent — which must exist, or the job fails. Snapshots without
   that prefix are never touched.
3. **Freeze → snapshot → release**, as one uninterruptible step: `virsh
   domfsfreeze`, `rbd snap create <image>@ncbackup-<chain>-<N>` for every disk
   at once in one hypervisor call, `virsh domfsthaw`. Without a guest agent a VM with several disks is `suspend`ed and
   `resume`d instead (one moment across disks); a single disk is snapshotted as
   it is (crash-consistent). A shut-off VM is not touched. The guest is released
   before any data is copied.
4. **Export** each disk: `rbd export-diff [--from-snap <parent>] <image>@<snap>
   -`, stdout streamed to `<dev>.<level>[.ncbackup.<N>].data.partial`; all are
   renamed once every disk is complete. The disks export side by side, each
   over its own hypervisor session (at most 4 at once), their output lines
   prefixed with the disk; one that fails stops the others. The stream is hashed and parsed on its
   way to the file: the SHA-256 goes to `<file>.sha256`, the extent index to
   `<file>.idx` (see File restore). With `compress`, the file holds the stream
   as zstd frames (see Compression); digest and index are still the stream's.
5. **Anchor:** the parent snapshot is removed, so each image keeps exactly one
   `ncbackup-*` snapshot — the newest point's. A `copy` keeps none and leaves
   the chain's anchor in place.

A **differential** (`diff`) is the same run with a snapshot that does not
stay: `ncbackup-<chain>-<N>-<timestamp>` is exported from the anchor of the
newest point `N` and removed again, so the anchor does not move and the next
differential holds everything since `N` once more. Its files carry
`<N>-<timestamp>` where a point's carry `<N>`
(`<dev>.diff.ncbackup.<N>-<timestamp>.data`). It is no restore point of its
own: the latest state of a chain is its points plus the newest differential
taken since the last one, and the next incremental replaces them. Without a
chain to add to, a `diff` runs as a full.

Saved with every restore point and differential, under virtnbdbackup's names
(`hypervisor/vmstate.py`; a differential's carry `<N>-<timestamp>`):

| File | Content |
|---|---|
| `vmconfig.ncbackup.<N>.xml` | the persistent domain XML |
| `<basename>.ncbackup.<N>` | the `<os>` `loader`, `nvram`, `kernel` and `initrd` files |
| `swtpm-<state file>.ncbackup.<N>` | the state of an emulated TPM |
| `autostart.ncbackup.<N>` | present when the VM is marked for autostart |
| `<dev>.ncbackup.<N>.rbd.json` | `rbd info` of the image: size, features, object size, data pool |
| `osinfo.ncbackup.<N>` | what the guest agent reports about the OS (only with an agent) |
| `bitlocker.recovery.key.<drive>.ncbackup.<N>` | a Windows volume's BitLocker protectors, read through the agent |

They are read on the hypervisor right after the snapshot (a fixed script,
regular files up to 256 MiB). A file the definition names but the host lacks
is noted in the job log; one that can't be read fails the backup. The guest
agent's part is best-effort. Libvirt secrets (cephx, TPM or disk encryption)
are not saved. A BitLocker recovery key is stored as plain text: the
repository must be protected accordingly.

A full writes the chain marker with `engine: rbd` and the disk → `pool/image`
map. An incremental becomes a new full when that map changed or an image no
longer has the chain's newest snapshot.

- **Failure / cancel:** the run removes its own snapshots and partial files;
  earlier points and the anchor snapshot stay. After a failed or cancelled
  incremental or differential the next backup continues the chain from that
  anchor. When a snapshot or file could not be removed, or the service was
  stopped mid-run, the next backup is a full. A
  started RBD job is cancelled between its steps (or by SIGTERM to a running
  export), never mid-freeze.
- **Frozen guests:** before quiescing, the release command is written to
  `<state dir>/rbd-frozen/<uuid>.json`; it is removed once the guest runs free.
  The release is retried, a guest that stays frozen fails the job, and markers
  left by a crashed process are acted on at startup and before the VM's next
  RBD backup.
- **Compression:** the backup server compresses, at zstd level
  `compress_level` (1 when left out); the stream crosses the network as Ceph
  sends it. A compressed file has the name of a plain one and is told apart
  by its first bytes. It is a standard zstd file of independent frames of
  equal size, each holding 128 KiB of the stream (the last one the rest) with a
  checksum, so `zstd -dc <file>` gives the `rbd export-diff` stream back and a
  read unpacks only the frames it touches. Frames of up to 1 MiB are read (files
  with a v1 index hold 1 MiB frames); larger or unequal frames are refused. A chain
  may hold plain and compressed files (§2): the chain marker records the
  setting of the full only. The space reserved for a backup stays the uncompressed
  estimate.
- **Verify:** each new file is read back once, unpacked if compressed, parsed
  as an rbd diff
  (complete, starts at the parent snapshot) and compared with the SHA-256 of
  the stream as it was received. On-demand verify checks every file of the
  chain the same way, replaced differentials included. A sound file whose index
  is missing or does not match what was parsed gets a new one.
- **File restore:** mounts work as for any chain (§9); `ceph/rbdmap.py` is the
  mapper. `ChainImage` (`ceph/rbddiff.py`) resolves each read to the newest write
  or zero record across the chain's files up to the chosen point, so nothing
  is copied. It takes each file's extents from its `<file>.idx` (header with
  the data file's size, its frame size and a SHA-256 of the tables, then 24
  bytes per extent and, for a compressed file, 8 bytes per frame: its offset in
  the file); a file whose index is missing, damaged or of another size is
  walked record by record instead, which reads about the whole file and unpacks
  all of a compressed one. The extents of the chain's files are merged into one
  map when the disk is mapped; a read copies from the files straight into
  nbdkit's buffer. nbdkit runs one thread (the plugin holds Python's lock) and
  its copy-on-write filter works in 4 KiB blocks. A mount keeps up to 64 MiB
  of unpacked frames per disk.
- **Restore** (§9): every disk goes into a new image
  `<image>-restored-<YYYYmmdd_HHMMSS>`, in its original Ceph pool or in that
  of the request's `pool` — a libvirt rbd pool on the target hypervisor
  (`…/pools?kind=rbd`). Either way the target hypervisor must have an active
  libvirt rbd pool for the Ceph pool an image goes into, or the job fails
  before any image is created; those pools are refreshed afterwards. On the target hypervisor: `rbd create`
  for every disk first — it fails on a taken name, so an existing image is
  never written — then `rbd import-diff --sparse-size 64K -` per chain file in
  order, fed from the repository over SSH, then the imported `ncbackup-*`
  snapshots are removed. Zero runs of 64 KiB blocks are left unallocated;
  shorter ones are written as data. The disks import side by side, as they export (at most 4 at once);
  one that fails stops the others. Each image is created with the parameters saved in its
  `.rbd.json`: object size, features, striping and — in its original pool
  only — the data pool. A backup without that file gets the pool's defaults
  (noted in the job log); saved values that are not safe in a command fail
  the restore before any image is created. An import reads its file from stdin, a compressed one unpacked
  on the way, so `rbd` reports
  no progress for it: the job publishes `Importing <file>: N% complete...`
  frames from how far the file has been read. `define` rewrites the saved `vmconfig` as `virtnbdrestore -c`
  does — no uuid, no MAC addresses, only the restored disks, on the new
  images — and defines it (not started unless `start`) as
  `<name>-restored-<YYYYmmdd_HHMMSS>`, or with `redefine` as `<name>`, which
  libvirt refuses while a VM of that name exists. A failed or cancelled
  restore removes the images it created, and only those (`rbd rm` is refused for a name without `-restored-`). A `pool`
  the VM's Ceph client can't use is written as the libvirt pool itself
  reaches Ceph (the monitors, cephx user and secret uuid of its `<source>`),
  and the VM defined gets its disk there the same way: a host of another
  cluster need not know the VM's client. A disk left in its own pool is
  restored that way too where the host has no libvirt secret of the uuid the
  saved definition names (`virsh secret-dumpxml`). A pool neither can use fails the
  job before any image is created, and so does a chain whose disks do not
  end at the same backup. The saved boot files are
  put back before the VM is defined, and the TPM state under the new VM's uuid
  after it, laid out as libvirt does (the emulator's user gets it at start) —
  only below `/var/lib/libvirt/`, and never over an existing file.
  A VM that was marked for autostart is marked again.
- **Anchor snapshots:** deleting a chain through the API removes the
  snapshots that chain left on its images, and a config write that stops
  backing a VM up those of all its chains
  (best-effort, through one of the cluster's hypervisors). An orphan's
  chains are asked for on the cluster its `meta.json` names; when that
  cluster is no longer configured there is no hypervisor to ask: remove a
  leftover with `rbd snap rm`.
- **Job I/O metrics:** the sampler reads each process some time before it
  ends, so the last reading of a backup or restore is raised to the bytes the
  job streamed (the length of the streams exported or imported, before
  compression).
- **Settings that do not apply:** `raw` (refused when the VM is
  added or updated; noted in the job log otherwise).

### Cancellation (clean hypervisor teardown)

Users can cancel a queued or running job from its page, select several
jobs to cancel together on the Jobs list, or run `nbctl jobs cancel <id>…`.
A queued job exits without starting its command.

1. For a running job, send **SIGTERM** to the process group before persisting
   `cancelling`. A history write failure cannot prevent the signal.
2. On clean exit, remove partial output created by this run or revert the
   interrupted incremental checkpoint. Cancellation during verification
   keeps the completed backup.
3. After the grace period, send **SIGKILL** and attempt container cleanup.
   Only recover the hypervisor after the writer exits. If the process or
   output reader remains stuck, mark the job failed and retain the VM and
   port reservations for the rest of the process lifetime.

On shutdown, stop scheduling and preserve queued backups for restart.
Running jobs receive a cancellation with a shutdown reason. Interrupted
backups use the configured failure alert thresholds.

### Failure handling & recovery

- **On failure** (non-zero exit, not a cancel): run `recovery.recover(uuid)`
  (idempotent `domjobabort` + `checkpoint-delete` + dangling-bitmap removal +
  checkpoint-store reset + stale socket/scratch cleanup), then send the failure
  alert. State `failed`.
- **Checkpoints/bitmaps** (chain-abandoning recovery, `checkpoints=True`):
  checkpoints are deleted **without** `--metadata` so libvirt also drops the
  qcow2 dirty bitmap (metadata-only would strand it → the next full fails with
  "Bitmap already exists"). Any *dangling* `virtnbdbackup.*` bitmap that remains
  is then removed directly — live via QMP `block-dirty-bitmap-remove` on a
  running domain (no downtime), else offline via `qemu-img bitmap --remove`. This
  leaves zero `virtnbdbackup.*` bitmaps, so the next full can't collide.
- **Checkpoint store:** virtnbdbackup's own `{uuid}/checkpoints` store is also
  emptied (scoped to chained backup jobs), so a stale definition whose bitmap
  was just removed can't fail the next full's *redefine* ("missing or broken
  bitmap"). A `copy` never uses this shared store — it gets its own per-backup
  checkpointdir — and a restore never touches it.
- **Pre-flight recovery.** If the VM's last non-skipped backup left the
  chain broken, the next backup checks free space, then recovers the
  hypervisor before starting the backup command. A failed free-space
  check leaves the previous chain state intact. Skips, restores,
  mounts and verification jobs do not change the backup recovery decision.
- **Recover-again:** if the fresh run also fails, recover once more — bounded, no
  retry loop.
- The shared `scratch_dir` is only cleared when no other job is running (its
  files aren't namespaced per VM).

#### Failure classification & auto-retry

Each message a backup/restore logs (and any plain-text output) is matched
against known virtnbdbackup/libvirt failure signatures (`_FAILURE_CLASSES`, akin to how
`discovery` classifies host-key errors). This drives two things:

- **Actionable error:** the job's `error` becomes a specific remediation hint
  instead of a bare `exit code N` — covering qcow2-v2 images (convert to qcow3
  or use `copy`), missing libvirt backup features, broken bitmap chains, a failed
  checkpoint *redefine* (missing/broken bitmap → use `copy` or clear the
  checkpoint store), the apparmor NBD-socket denial, and an NBD connection that
  was lost or stalled past `runner.nbd_timeout`. These still **fail** the
  job (no auto-fix).
- **Auto recovery + retry (once, in place):** two cases carry a `remediation` and
  get a single automatic recovery-then-retry:
  - `cannot acquire state change lock` → `domjobabort` only
    (`recovery.recover(checkpoints=False)`, keeping the chain so an inc
    continues), then retry.
  - `Bitmap already exists` (dangling bitmap) → full chain-abandoning recovery
    (`checkpoints=True`, which removes the stranded bitmap live/offline as above,
    but with no `output_dir` so the fresh chain is kept), then retry the full.
  If the retry still fails, the job fails with the classifier hint. One retry
  only — never a loop; the on-failure recovery also runs in the `finally`, so the
  *next* run starts clean regardless.

### Executed-command visibility

Each job records an ordered `commands` list (`{phase, argv, started_at,
duration_seconds}`, phase ∈ `discovery`/`backup`/`verify`/`restore`/`recovery`;
`duration_seconds` is stamped when the phase's subprocess exits — per-phase
latency for free). Secret flags (`--password`, and token/secret/key-ish flags)
are scrubbed before storing/streaming. Exposed in `GET /jobs/{id}` and as
distinct `command` events on the stream; suppressed by
`api.expose_commands: false` or the client `--no-commands` flag.

---

## 7. Progress streaming, history & logs

- virtnbdbackup, virtnbdrestore and virtnbdmap run with `--json`: each log
  message is one JSON object per line (`time`, `level`, `module`, `function`,
  `thread`, `message`, optional `exception`). `engine.parse_log_record` reads
  it; the log and stream show it in the tools' plain-text layout. Decisions
  read the record's `message`: the threshold skip, failure classification, the
  `--printonly` size estimate and virtnbdmap's "Done mapping" signal.
  `virtnbdrestore -o dump` prints a JSON array on stdout, parsed as such.
- Subprocess output is read splitting on both `\n` and `\r`. A segment that is
  not a log record is a **progress redraw** when `\r`-terminated *or* it matches
  a tqdm bar signature (`\d{1,3}%\|`) — covering virtnbdbackup's positioned
  multi-disk bars which end each frame with `\n` — and otherwise plain text
  from outside the tools' logging (kept as a line). ANSI control sequences are
  stripped; blank clear/padding lines are dropped.
- **Progress frames** stream live as `progress` events but are **never
  persisted** to the log. Committed lines are appended to the per-job log file
  and streamed as `line` events. The pub/sub keeps only the latest progress
  frame (bounded), so a late subscriber sees the current bar once.
- **Job history** (`store.py`, SQLite): filtered, newest-first, keyset-paginated
  by a compound `(created_at, id)` cursor. History is operational only; catalog,
  restore, delete, and storage never read the DB.
- **SSE:** `GET /jobs/{id}/stream` replays buffered output then follows to
  completion (or replays the stored log for a finished job); `GET /jobs/stream`
  streams global lifecycle events (`job.queued`/`planned`/`started`/`progress`/`finished`).
- Memory is bounded: SSE subscriber/event queues drop oldest on overflow;
  finished jobs are evicted from the live registry beyond a cap (served from the
  store + on-disk log thereafter).

---

## 8. Retention & orphans

### Retention (`catalog.apply_retention`, whole chains only)

- `unit: rotations` — keep the newest `count` chains.
- `unit: days|weeks|months` — delete chains whose start (from the chain-folder
  timestamp, else mtime) is older than `now − count·unit` (months = calendar
  months).
- **Safety invariant:** never delete the newest **functional** chain (one with a
  complete base across the expected disks for RBD). The stable key includes
  the repository, rotation and chain. An incomplete newer base cannot
  displace the last restorable backup.
- Applied **automatically after every successful backup** (under the per-VM
  lock) and **on demand** via `POST /cleanup` (dry-run by default;
  `?force=true` acts (the same confirmation flag as the destructive
  DELETEs); busy VMs reported in `skipped_busy`; orphans untouched).

### Orphans (VM removed from config, backups kept)

- No inventory write deletes a backup. Every write to a cluster (the cluster
  itself, its protection, hypervisors and hand-picked VMs) compares the VMs
  backed up before and after it, both against the same last read of the
  cluster. A VM that stops being backed up is reserved before the config is
  saved (**409** while it has a job, nothing saved). The saved write is
  audited; then its `meta.json` (name/cluster/raw/deleted_at) is written in
  every repository holding it and the snapshots its Ceph RBD chains kept are
  removed, every chain's, since a `copy` leaves the snapshot with the chain
  before it. Only the images a chain backed up, as its `chain.meta.json`
  records them, are touched: each is asked once, for the snapshots of the
  chains that hold it, with the authentication the newest of them has. A `meta.json` that cannot be written is a 500 that says the
  change is saved, and an `inventory.vm.orphan` audit entry naming the VM.
  Deleting a VM's entry changes nothing while a rule or its cluster's `mode`
  still backs the VM up.
- A changed zone, or a cluster never read, takes no VM's protection by
  itself: the comparison uses the last read whatever its source.
- A VM that stops being backed up without an API write (gone from CloudStack
  or its host at a later read, or a config file edited by hand and taken at
  start) keeps all its backups and is listed as an orphan, with no
  `meta.json` written.
- Orphans are **listable** (`GET /orphans`), **restorable** (require an explicit
  `target_cluster` or `target_hypervisor`; `meta.json` supplies name + raw), and **prunable**
  (`DELETE /vms/{uuid}/backups?force=true`). Retention never touches them.

---

## 9. Backup, restore, catalog, storage, scheduling

- **Manual backup:** `POST /vms/{uuid}/backup {level?}` starts one now —
  `level` ∈ `auto|full|inc|diff|copy` overrides the VM's `type`. 409 if
  busy. The answer is the queued job (§6): what keeps it from starting shows
  as that job failing, not as an error of the request. Subject to the free-space guard, the per-VM `threshold` (may end
  `skipped`), and a post-backup verify phase (§6).
- **A backup later:** `POST /schedules/oneoff {uuid, run_at, level?}` persists
  a pending one-off the scheduler fires at `run_at`, which must be in the
  future (422 otherwise). The answer is the one-off;
  `GET /schedules/oneoff/{id}` follows it through `firing` to `fired` or
  `skipped`, each with the `job_id` of its job, or to `missed` or `cancelled`.
- **Several VMs at once:** `POST /schedules/oneoff/batch {uuids, level?,
  run_at?}` (1–500 VMs, each once). Every VM becomes a pending one-off, due
  now when `run_at` is omitted, else at that future time, and the scheduler queues a job for each. An unknown VM refuses the whole request
  (404). A VM that is busy when its turn comes is recorded `skipped`, one that
  can't start as a failed job. The web UI's VMs page sends this for the VMs
  selected there, `nbctl backup` for more than one uuid.
- **Verify (on demand):** `POST /vms/{uuid}/verify {rotation?, chain?}` — a
  standalone `kind="verify"` job running `virtnbdrestore -o verify` on the chosen
  (default newest) chain, under the per-VM lock. Works for orphans too. 202. An
  RBD chain is checked in-process (§6).
- **Restore:** `POST /vms/{uuid}/restore` — body: `pool` (a libvirt
  storage pool from `GET /clusters/{cluster}/hypervisors/{hypervisor}/pools`, images land in
  `<pool>/<uuid>`, never an arbitrary path; required unless the chain is Ceph
  RBD, where it is a libvirt rbd pool from `…/pools?kind=rbd` and defaults to
  each disk's own Ceph pool), `rotation`+`chain` (default latest),
  `repository` (disambiguates a chain in several), `until` (point-in-time
  checkpoint token, e.g. `virtnbdbackup.2`: one of the chain's
  `restore_points` or the base of a chain that holds nothing else, any other
  is refused), `target_cluster` (default: the VM's
  own cluster; restores onto another cluster), `target_hypervisor` (default:
  current owner via discovery, else the cluster's first), `mode`
  (`files_only` | `define`, default `define` = `-c -D`, not started; a
  CloudStack zone takes `volumes` | `replace` | `new_vm`, below), `redefine`
  (default false → isolated `{name}-restored`), `start` (default false; for
  a new VM, so `define` without `redefine` or `new_vm`: `virsh start`, or
  CloudStack's `startVirtualMachine`, once it has its disks and NICs; one
  that does not start fails the job and stays; a restore cancelled before
  then starts none, nor does one whose virtnbdrestore logged an error, which
  fails the job even when the tool exits 0), `disks` (not for `define` or
  `new_vm`: target devs to reconstruct, `[]` = all). Since virtnbdrestore's `-d` takes one dev, a disk
  subset runs it once per disk as sequential phases in the one job. Also restores
  orphans (explicit `target_cluster` or `target_hypervisor` required). A
  `define` restore of a backup with raw disks (`raw: true`, by the VM
  definition saved in the chain; assumed when none is readable) is refused:
  virtnbdrestore copies them but leaves the defined copy on the source VM's raw
  disk files. Restore them `files_only`. A Ceph RBD chain is restored with
  `rbd import-diff` (§6).
- **What a restore may change.** All optional; without them a restore is as
  described above.

  | Field | For | Meaning |
  |---|---|---|
  | `name` | `define`, `new_vm`, `volumes` | the VM's name, or the volumes' (`<name>-<dev>`), as given: no timestamp is added. Not with `redefine`. In a zone it is a host name (letters, digits, hyphens, 63 at most) |
  | `pools` | every mode | target dev → pool, for single disks; `pool` takes the others. A file chain's disks go to more than one pool with one virtnbdrestore run per disk; a `define` of a file chain takes one pool, as virtnbdrestore defines from one directory |
  | `nics` | `define`, `new_vm` | one entry per NIC the restored VM gets, by its position `nic` (from 0) in the VM backed up; a NIC not listed is left out. Without `nics` every NIC is as it was. `keep_mac` gives it the MAC address it had (default: a new one). KVM: `bridge` or `network` (a libvirt network) to connect it to, default where it was. Zone: `network` (a CloudStack network id, default the one it was on) and `ip` (default: a new address); the first entry is the default NIC. A MAC or IP address the VM still has on that network is refused |
  | `owner` | `new_vm`, `volumes` | `{domain, account}` or `{project}`, CloudStack ids: who the VM and volumes belong to (default: the original owner). Security groups and SSH key pairs are an account's: a VM for another owner gets that owner's defaults |
  | `offering` | `new_vm` | a compute offering id (default: the original). A custom offering takes a CPU and memory size, which a restore gives with the VM's own offering only: another custom one is refused |
  | `template` | `new_vm` | a template id (default: the original), one its owner can deploy in the zone: its own or a public one. It gives the VM its OS type; its disk is not used |

  Checked before any disk is written, in the job's plan: a `name` no VM of
  the hypervisor (KVM) or the owner (zone) has; each `bridge` and `network`
  on the target hypervisor; in a zone, that the owner exists, the offering
  exists, each NIC's network is one the owner can use in the zone and an `ip`
  lies in its network, and for a VM that boots with UEFI that CloudStack
  reports a host of the zone as able to start one (`listHosts`,
  `ueficapability`). On a KVM cluster the NICs of a file chain are set
  after virtnbdrestore defined the VM (`virsh dumpxml --inactive`, `virsh
  define`); an RBD chain's definition is written with them.
- **Between a KVM cluster and CloudStack.** A VM's backup is restored onto
  any cluster of its storage kind: a file chain into a file pool, an RBD
  chain into a Ceph RBD pool. No disk is converted, so a pool of the other
  kind is refused.
  - *Into a zone* a VM CloudStack does not describe (a KVM cluster's, or a
    zone's that is gone and was backed up without its description) becomes
    `volumes`, or a `new_vm` that takes `owner`, `offering`, `template` and
    `nics` with a network for each NIC kept. Its NICs are those of the
    definition saved with the restore point, in its order, the first the
    default one; `keep_mac` gives one the address libvirt had. UEFI and
    secure boot are taken from that definition. The default name must be a
    CloudStack name, or `name` is required.
  - *Onto a KVM cluster* a zone's VM is restored with `define` from the
    definition CloudStack gave it: `nics` names a bridge or network of the
    target host for each NIC kept.
- **A copy's console.** A VM defined under a new name whose console
  (`<graphics>`) listens on an address that is one host's own, as
  CloudStack's VMs do, listens on libvirt's default instead: another host
  can't bind it. Addresses any host has (`0.0.0.0`, `::`, loopback) stay,
  and so does everything with `redefine`.
- **A new VM in another zone.** `new_vm` into another zone of the same
  CloudStack server takes `nics` with a network for each NIC, as the
  original networks are the other zone's. The template must be available
  in the target zone: CloudStack refuses the deploy otherwise, after the
  volumes are imported, unless a `template` of that zone is given. A
  description from another server is refused.
- **Check without restoring:** `POST /vms/{uuid}/restore/check` takes the same
  body and answers `{ok, error, hypervisor}`: the request and the plan are
  checked as the job checks them, nothing is queued or written, and a busy VM
  is not refused.
- **Several VMs at once:** `POST /restores/batch {restores: [{uuid, …}]}`
  (1–100, each a restore body with its VM's `uuid`) queues one restore job
  per VM. `redefine` and mode `replace` are refused (422): a batch writes
  over no VM or disk. The batch is accepted whole or not at all: every VM is
  reserved and every request checked as a single restore's is at submit, then
  the jobs are stored in one write and only then started. A busy VM (409) or
  a refused request (400, naming the VM) queues nothing and frees every VM.
  A job that fails after that fails alone. The write, the start and the
  audit entry run to their end though the request is cancelled meanwhile, as
  they do for a backup and a verify: a stored job always starts and is
  audited. Shutdown waits for a submission under way, then drains the jobs
  it started with the rest.
- **In the web UI** a restore takes five steps: source (restore point,
  result, whether a new VM is started, disks), target (KVM cluster or CloudStack, zone, host, name, owner,
  offering, template), storage (a pool per disk), network (what each NIC connects to,
  its IP and MAC) and review, which shows the server's check of each restore
  and starts nothing while one is refused. A pool of the other storage kind
  is listed as needing conversion and can't be chosen. A step already taken is a link
  back to it. Several VMs selected on the VMs page take the same steps, each
  listing every VM with its own choices under a bar that replaces a target,
  pool or network on every VM that has it; they are sent as a batch.
- **What a restore point holds:**
  `GET /vms/{uuid}/backups/{rotation}/{chain}/source?until=&repository=&target_cluster=`
  gives the VM's name, its disks (`path`, or `ceph_pool` and `image`) and its
  NICs (`kind`, `source`, `mac`, `model`) from the definition saved with the
  restore point, and for a zone the VM as CloudStack describes it (owner,
  offering, NICs with network, IP and MAC address): from CloudStack while it
  has the VM, else as saved with the chain.
- **A restore is queued at once, as a backup is.** The request is checked
  against what it and the repository show (the mode for the cluster, the
  target hypervisor's name, the chain, `pool` for a file chain, raw disks,
  the disks of a hand-over): that is refused with 400. The job then plans
  itself (`job.planned`): it picks the hypervisor, asks it for its storage
  pools and, for a hand-over, asks CloudStack. What stops it there fails the
  job with `failed to start: …` before anything is written, and leaves the
  chain as the job before it did. Verify and mount read the repository only:
  they too return once their job is recorded.
- **Restore into a CloudStack zone.** No domain is defined in a zone:
  `define` is refused there (400), and the modes below are refused for a KVM
  cluster. The disks are restored as for `files_only`, then handed to
  CloudStack, with the key of the zone's server:

  | `mode` | After the disks are written |
  |---|---|
  | `volumes` | each disk is imported as a volume (`importVolume`), named `<vm>-restored-<YYYYmmdd-HHMMSS>-<dev>`, owned by the VM's account or project |
  | `replace` | the volumes are attached to the VM in place of its own, by device (`vda` is device 0, `vdb` 1, …). The VM must be `Stopped`, at submit (400) and again before the swap. Its own volumes stay, detached. A swap that fails puts them back |
  | `new_vm` | a VM named `<vm>-restored-<YYYYmmdd-HHMMSS>` is deployed like the original (zone, offering, template, networks, security groups, owner, boot type), not started unless `start`, and gets the volumes in place of the unwritten disks it was deployed with. Its IP and MAC addresses are new unless `nics` keeps them |

  `disks` selects devs for `volumes` and `replace`; `new_vm` takes every disk.
  Checked before any disk is written: the VM in CloudStack (or, for `new_vm`,
  the description saved with the chain), and that each target pool is an `Up`
  storage pool of the zone. A file is moved from `<pool>/<uuid>` to the pool's
  own directory under a new UUID name (`ln`, so no existing file is written
  over), as CloudStack lists only that directory. CloudStack imports no volume
  under 1 GiB and deploys a VM only while its template exists. A hand-over
  that fails leaves the restored disks and the volumes imported so far, named
  in the job's error; nc-backup stops and deletes no VM, and starts only a
  new one it was asked to.
- **Catalog** derives the chain list and per-chain
  detail from disk. Deleting a chain requires
  `?force=true` and an exclusive VM reservation. Both listings expose a chain's
  `restore_points` (`--until` tokens, derived from `.data` filenames: full = `0`,
  then each increment's checkpoint name; empty for a chain that holds its full
  alone, whose base (`virtnbdbackup.0`, `ncbackup.0` for RBD) a restore or a
  mount takes all the same; a differential is no point, but under one the full
  is listed) and its
  `disks` (target devs), and its `engine`; the chain list also gives an RBD
  chain's `ceph_pools` (the Ceph pools of its images). Raw disks are always full-copied
  (dirty bitmaps are qcow2-only).
  An incomplete RBD increment blocks verification, continuation and a
  default restore. An explicit `until` can select a complete earlier point,
  including `ncbackup.0` when only the full backup remains intact.
- **File restore (read-only mount):** `POST /mounts {uuid, rotation, chain,
  point?, disk?}` maps one disk of a chain to a `/dev/nbdN` with `virtnbdmap`
  (nbdkit COW overlay — the backup files are never modified) and mounts its
  filesystems read-only, returning a `mount_id` + the mounted roots. `disk`
  defaults to the chain's first; `point` picks a restore point as a restore's
  `until` does (default: latest).
  The mapper finds the disk's files itself (`-a --disk`): the latest state ends
  with the newest differential taken since the last incremental, and `point`
  is its `--until`. The base is mapped by its file alone, so a later backup
  that cannot be read does not keep it from being mounted.
  Then `GET …/mounts/{id}/ls?path=` browses directories and
  `GET …/mounts/{id}/download?path=` streams a single file; `DELETE …/mounts/{id}`
  cancels pending mount commands and waits for teardown before freeing the
  device. A mapper that survives SIGKILL keeps its device reserved until a
  later close succeeds. `GET /mounts` lists all open
  sessions. Local operation (no hypervisor). Refused (409) while a job runs for
  the VM — the newest increment may be mid-write. A Ceph RBD chain is mapped
  by `ceph/rbdmap.py` instead: nbdkit serves the chain's diff files through a
  Python plugin under the same COW filter, and `qemu-nbd` binds the export to
  the device.
  **Path safety:** every `path`
  is resolved and confined to the mount root (`..` and symlinks that escape,
  including guest-absolute ones, are rejected); listings never follow an escaping
  symlink, so no host metadata leaks. Sessions are reaped after
  `system.mount_idle_timeout_seconds` (default 1800, 0 disables) and all are torn
  down on shutdown. `MountManager` allocates devices from
  `system.mount_nbd_first..mount_nbd_last` (default 0–15) and mounts under
  `system.mount_dir`. **Requires** the host to expose `/dev/nbd*` with the `nbd`
  module loaded (`modprobe nbd max_part=16`), `nbdkit` installed, and the API
  container to hold `CAP_SYS_ADMIN` with an unconfined AppArmor profile
  (see the compose file / the `nbd` target of `scripts/Makefile`); without them, mount opens
  fail cleanly and backups/restores are unaffected. LVM/LUKS guest layouts are
  currently skipped.
- **Storage:** `GET /repositories` (per-repository volume total/used/free,
  computed on-demand; `?vms=true` adds a per-VM breakdown of used
  bytes/chains/points/newest), `GET /vms/{uuid}/storage`. The per-VM breakdown is **not** walked in-band — it
  is served from a background-refreshed snapshot (`RepositoryCache`), because
  stat-walking the whole backup volume on every open is slow on NFS and, run
  in-band, starves the asyncio event loop (many stat-churning threads vs the one
  loop thread under a single GIL) and the running backups' IOPS. One
  single-threaded walker recomputes the snapshot on a timer
  (`system.repository_refresh_seconds`, default 900) and, debounced, whenever a
  backup finishes (`job.finished`); a `ChainSizeCache` keyed on each chain dir's
  mtime skips re-stat'ing unchanged (immutable, completed) chains. The response
  carries `vms_as_of`; `?refresh=true` forces a fresh walk. The cache is
  in-memory and always rebuildable — it never touches `history.db`, keeping the
  catalog filesystem-derived.
- **Scheduling:** APScheduler `AsyncIOScheduler` in the `serve-api` lifespan —
  one `scheduler.CronSchedule` trigger per scheduled VM calling
  `submit_backup`, with `misfire_grace_time` + coalescing (a window missed
  during downtime runs once on restart). The trigger reads the schedule with
  croniter, as `rotation` is read: its first lookup includes its start time, so
  a saved run due at that second still fires; later ones start after the last
  run. The validator refuses a one-value range (`mon-mon`, `5-5`), which
  croniter reads as every value, a random one (`R`), one with no such date
  (`0 1 31 2 *`) and a year field, with which the runs end. The web UI shows what the gateway reads (`POST
  /gateway/cron`): the same validators and croniter.
  The next run is stored in the same transaction as the queued or skipped job.
  On a reload or restart a stored run of the unchanged schedule that is already
  due is caught up within the grace; any other next run is computed afresh, so
  one stored under an earlier reading of the schedule never delays it. A reload
  works out every trigger before it replaces the current ones. A busy VM or a stopped CloudStack VM under
  `skip_stopped` produces a `skipped` job without an alert. Other startup
  failures produce a `failed` job and follow the configured alert policy.
  The schedules follow the config as backed up: they are rebuilt when an
  inventory read changes which VMs are protected or their settings.
  `schedule`/`rotation` are cron-validated at config time and reject expressions
  that set both day-of-month and day-of-week (APScheduler ANDs; cron ORs).

- **One-off recovery.** Claiming a pending request reserves its `job_id`.
  While `firing`, the job may not yet exist. On restart, a matching job
  completes the claim, as `skipped` when that job is, else `fired`. A
  reserved ID without a job returns to pending.
  A claim without a reserved ID becomes `missed` to avoid duplicate backups.
  A submission that fails while the service runs marks the request `missed`.
  A request whose VM is busy becomes `skipped` and keeps the reserved ID: it
  is the ID of the skipped job.

### Metrics

All metrics are **derived and disposable** (`{state_dir}/metrics.db`, SQLite) —
never source of truth; losing the DB costs only charts and last-known caches.
Master switch: `system.metrics_enabled` (disabled → the `/metrics/*` routes
return 503 and nothing records).

**Recording.**
- *Per-job:* while a backup/restore runs, its subprocess's `/proc` I/O, socket,
  CPU and RSS counters are sampled every `metrics_sample_seconds` (fine
  series); one coarse summary per succeeded job (avg/peak disk + network rates,
  duration, byte totals) — recorded for backups, verifies and restores (`kind`).
  The summary carries `verify_seconds` — the stamped `verify` phase time of a
  backup's inline verify or of a standalone verify job; NULL when no verify ran.
- *Authoritative sizes (compute-once):* after every successful backup the just-
  written chain is measured exactly once — `virtnbdrestore -o dump` for the
  logical (`dataSize`) bytes and an `os.stat` of the chain's `.data` files for
  the stored bytes — yielding a true **compression ratio** (a per-run delta on
  the summary; chain totals in `chain_stats`). The two are recorded as a pair:
  when either cannot be measured (a failed dump is logged as a warning) the
  chain keeps its previous pair and the job is not affected. Per-VM totals and
  their ratio sum only chains with both.
- *`chain_stats` read-model:* one row per chain, keyed
  `(repository, uuid, rotation, chain)` — size/points/restore points/disks
  (walk-owned) + logical/stored/compression (finalize-owned; disjoint columns).
  The repository walk writes through, reconciles deleted chains, and seeds the
  mtime-keyed `ChainSizeCache` on restart, so unchanged chains are never
  re-stat'ed or re-dumped. Reads are row-capped (newest first) and report
  `truncated` when the cap drops rows — never a silent cut. Catalog routes
  stay filesystem-derived (§14).
- *Host:* scalars every `metrics_sample_seconds` (CPU%/iowait/per-core, memory
  + cache + swap, load average, proc counts, context switches, own-process
  CPU/RSS/fds); per-device disk/network/filesystem detail rows at a fixed
  ≥30 s spacing to bound growth. Local `/proc`//`/sys`/`statvfs` only.
- *vm_state:* last backup **and** last verify per VM (a backup's inline verify
  counts; `succeeded` is only set after it passes). It holds the libvirt
  domain's name; `GET /metrics/vms`, which the gateway mirrors, names a
  protected VM as configured (a CloudStack VM's name is not its domain's).
- Retention: fine series (resource/host/detail) per
  `metrics_fine_retention_days`; summaries/usage per `metrics_retention_days`;
  `vm_state`/`chain_stats` are reconciled, not time-pruned.
- Size cap: behind the day tiers, `metrics_max_bytes` bounds the database. Over
  budget, the daily prune drops the oldest **fine** samples until it fits, then
  vacuums; summaries and repository usage are reached only if discarding every
  fine sample still isn't enough. They are ~0.3% of the bytes but the only
  surviving record of a backup's duration, compression and stored size, so they
  are never traded away for space the fine series can supply. The gateway's
  `fleet-cache.db` is bounded the same way by `cache.max_bytes` — job rows first
  (they carry the command blobs), then summaries and mirrored audit — checked
  hourly, since a vacuum locks the file.

**Serving.**
- JSON series under `/api/v1/metrics/*` (repository/VM usage, per-job series,
  host + per-device series, per-chain stats, per-VM read-model, success-rate
  aggregates, repository growth **forecast** — least-squares growth/day +
  days-until-full over the recent window). `GET /metrics/repositories/series`
  batches every repository's usage series + latest snapshot + forecast into one
  payload, so the gateway's cross-server view is one call per server.
- `GET /metrics/prometheus` — Prometheus/OpenMetrics text exposition of the
  current state (`nc_backup_*` gauges/counters; bounded labels only). Behind
  the same mTLS as every route, gated by `metrics.read`: the scraper
  authenticates with the dedicated `metrics` client cert
  (`nc-backup-metrics.pem`/`.key`, minted by `pki init`). Alerting and long-horizon
  forecasting (`predict_linear`) belong to the scraper. Running
  `node_exporter` alongside is optional — nc-backup's host metrics keep the
  built-in UI self-contained, and Grafana joins the two on `instance`.
- `GET /metrics/stream` — SSE push of fresh samples (`host`, `host_detail`,
  `resource` events) as they are recorded; the web UI's live charts redraw on
  these instead of polling. Bounded per-subscriber queues, drop-oldest.

---

## 10. API surface (v1)

Base path `/api/v1` (except `/health`). All behind mTLS. Bodies are the Pydantic
models. `docs/openapi.api.yaml` is the generated schema: each operation lists
the permissions it needs (`x-permissions`, and in its description) and its
error responses, and a test keeps the file equal to the app's.

**Errors** have one shape: `{"detail": {"code", "message", …}}`. `code` names
the status (`bad_request`, `unauthorized`, `forbidden`, `not_found`,
`conflict`, `validation`, `bad_gateway`, `unavailable`, …) unless the error
has one of its own:

- `validation` (422) adds `errors`: one `{loc, msg}` per refused value, for a
  request that does not match its model, for a config that does not
  validate and for a rule a route checks itself (`loc` then empty). The
  refused value is never echoed.
- `vm_busy` (409) adds `running_job` (§6).
- `internal` (500), for a failure the API did not foresee, says
  `internal server error` and no more; the log has the rest.

The schema declares per operation what it answers: 403 where a permission is
needed, 404 where the path names something, 422 where it takes input, 500
everywhere, and the 400, 409, 502 and 503 of the routes that answer them
(`errors()` on the route). The test suite fails on an error a route answers
without declaring it.

**Lists** are paged in one of two ways, or are complete:

- *Inventory*, `GET /vms`: `limit` and `offset`, with `total`.
- *History*, `GET /jobs`, `GET /audit` and `GET /metrics/backups` across VMs:
  newest first, `limit` and `cursor`; a full page carries `next_cursor` in the
  body, to pass back for the next (older) page. A `cursor` of `/jobs` or
  `/metrics/backups` is `<ISO 8601 time>|<id>`, one of `/audit` a row id;
  anything else is a 422.
- `GET /schedules`, `/backups`, `/orphans`, `/mounts` and `/inventory` answer
  with everything there is.

`since` and `until`, on `/jobs`, `/audit` and `/metrics/*`, are ISO 8601 times
(one without an offset is UTC), compared as times; other text, a number of
seconds included, is a 422. `uuid` is no filter of `GET /vms` or `GET
/backups` (422, naming `GET /vms/{uuid}` and `GET /vms/{uuid}/backups`):
ignored, it would answer with every VM.

| Method & path | Purpose |
|---|---|
| `GET /health`, `GET /api/v1/status` | liveness; service/scheduler/mTLS summary |
| `GET/PATCH/PUT /config`, `GET/PATCH/PUT /config/{section}` | read/merge-patch/replace whole or one section (redacted); writes are `config.admin` |
| `POST /config/secret` | reveal one declared secret field (`config.admin`, audited, `no-store`) |
| `POST /config/validate` | dry-run a merge-patch body (`config.admin`): validates, writes and audits nothing, returns `{ok, errors[]}` — the fleet write preflights here |
| `GET/POST /clusters`, `GET/PUT/PATCH/DELETE /clusters/{cluster}` | cluster CRUD on the config as written (PATCH merge-patches). A write that stops backing a VM up leaves its backups as an orphan and is refused (409) while that VM has a job; the same holds for the protection, hypervisor and VM routes below |
| `GET /inventory?vms=` | the clusters as they are backed up: each with the hypervisors it is reached on, every protected VM with its effective settings, and their count (`protected`). `vms=false` leaves the VMs out: what a restore's target picker and the web UI's cluster lists read |
| `GET /vms?q=&cluster=&limit=&offset=` | the protected VMs by name, a page at a time (`limit` 1–5000, default 100): `total` matches and, per VM, its effective settings, `cluster`, last-seen `state` and `hypervisor`, `last_backup_at`/`last_backup_status`/`last_backup_ok_at` and `next_run`. `q` keeps the VMs whose name, UUID or cluster contains it (case ignored); `cluster` those of one cluster. The web UI's VMs page and backup dialog read a server's VMs through it, so a search or a page costs one page of rows |
| `GET /vms/{uuid}` | one protected VM, the row `GET /vms` gives it; 404 when it is not backed up (an orphan is under `GET /orphans`). The web UI's VM page reads it and shows an orphan on a 404 |
| `GET /vms/names?uuid=…&uuid=…` | `names`: the name of each VM asked for (at most 200), as protected, else as last backed up, for one gone from the config; a VM with no name known is left out. The web UI names the VMs of the jobs, schedules and metrics it shows with it |
| `GET/PUT /clusters/{cluster}/protection` | the cluster's `protection` (PUT replaces it whole: a setting left out is inherited, one written `null` is set) |
| `GET /clusters/{cluster}/inventory?refresh=&uuid=` | every VM picked by hand or seen on the cluster (`uuid`: the one VM): `status` (`protected`/`excluded`/`unprotected`), deciding `rule`, `listed`, effective `settings`, per-setting `sources` (`default`/`rule`/`vm`; absent = built in) and last backup; plus a zone's `hosts` with the hypervisor entry or the `error` each gets |
| `GET/POST …/hypervisors`, `GET/PUT/DELETE …/hypervisors/{hypervisor}` | hypervisor CRUD |
| `GET /clusters/{cluster}/hypervisors/{hypervisor}/pools?kind=file\|rbd` | storage pools on a host — the valid restore `pool` choices: `file` (default) lists dir/fs/netfs pools, `rbd` the Ceph RBD pools. A KVM cluster's host is asked for its libvirt pools; a zone's host gets the pools CloudStack lists for it, each with its CloudStack name as `title` |
| `GET /clusters/{cluster}/hypervisors/{hypervisor}/networks` | what a restored VM's NICs can connect to on a KVM cluster's host: its libvirt networks (`virsh net-list`) and its Linux bridges (`ip link show type bridge`) and Open vSwitch bridges (`ovs-vsctl list-br`, kind `ovs`), both over SSH; the valid `network` and `bridge` choices of a restore's `nics`; needs `restore.run` |
| `GET /clusters/{cluster}/cloudstack/domains`, `…/owners?domain=`, `…/networks?domain=&account=` or `?project=`, `…/templates` (the same owner), `…/offerings` | a zone's CloudStack server asked for what a restore can choose: domains, a domain's accounts and projects, the zone's networks an owner can use and the KVM templates it can deploy, compute offerings. Read on request, never kept; needs `restore.run` |
| `GET /clusters/{cluster}/domains/{uuid}/engine` | which engine would back up a domain, configured or not, and why it would be refused |
| `GET/POST …/vms`, `GET/PUT/DELETE …/vms/{uuid}` | CRUD of the VMs picked by hand (POST accepts one or a batch, all-or-nothing); an entry holds only the settings the VM sets itself |
| `GET /clusters/{cluster}/discover` | discover all libvirt domains on the cluster's hosts (each flagged `configured`, with the `cloudstack` VM of its UUID; a KVM cluster leaves out the domains CloudStack runs, unless picked by hand in it) |
| `GET/POST /virtual-infrastructure`, `GET/PATCH/DELETE /virtual-infrastructure/{name}` | virtual infrastructure CRUD (keys redacted; PATCH merges, a new `url` needs both keys) |
| `GET /virtual-infrastructure/{name}/zones?refresh=` | its zones, each with its KVM host and VM counts and the `cluster` that backs it up |
| `GET /virtual-infrastructure/{name}/vms?refresh=` | its VMs, each with the `cluster`/`hypervisor` running its domain and `configured` (backed up) |
| `GET /clusters/{cluster}/status` | cluster status: per-hypervisor libvirt reachability (`up`/`down`/`unverified`), probed on demand and TTL-cached; untrusted SSH hosts are reported without being contacted |
| `GET /schedules` | recurring cron schedules (with next-run times) + every pending one-off backup (started ones are in the job history) |
| `POST /vms/{uuid}/backup` | back a VM up now (`{level?}`): the queued job (202), 409 if busy; needs `backup.run` |
| `POST /schedules/oneoff` | schedule a backup for later (`{uuid, run_at, level?}`, `run_at` in the future): the pending one-off; needs `backup.run` |
| `POST /schedules/oneoff/batch` | a pending one-off for each of several VMs (`{uuids, run_at?, level?}`; no `run_at` is now, a given one is in the future; all or none); needs `backup.run` |
| `GET /schedules/oneoff/{id}` | one one-off in any status (`pending`, `firing`, `fired`, `skipped`, `missed`, `cancelled`) with the `job_id` of its job |
| `DELETE /schedules/oneoff/{id}` | cancel a pending one-off (404 unknown, 409 already run/cancelled); needs `backup.run` |
| `POST /vms/{uuid}/verify` | verify a chain on demand (202) |
| `POST /vms/{uuid}/restore` | restore job (202) |
| `POST /vms/{uuid}/restore/check` | whether that restore would start: `{ok, error, hypervisor}`; nothing is queued |
| `POST /restores/batch` | one restore job per VM (`{restores: [{uuid, …}]}`), all or none: every VM is reserved and every request checked before any is queued, so a busy VM (409) or a refused request (400) queues nothing; no `redefine` or `replace` |
| `GET /vms/{uuid}/backups/{rotation}/{chain}/source?until=&target_cluster=` | what a restore point holds: name, disks, NICs and, for a zone, the VM as CloudStack describes it; needs `restore.run` |
| `GET /vms/{uuid}/location` | which hypervisor currently defines the VM, its `engine` (by its disks) and any `problem` that keeps it from being backed up |
| `GET /backups?repository=` | the whole catalog: every VM's chains in every repository (`repository`: in that one) |
| `GET /vms/{uuid}/backups?repository=` | one VM's chains, configured or orphaned, in every repository holding it (`repository`: in that one) |
| `GET /vms/{uuid}/backups/{rotation}/{chain}` | chain detail |
| `DELETE /vms/{uuid}/backups/{rotation}/{chain}` | delete a chain (`?force=true`) |
| `POST /mounts`, `GET /mounts?uuid=` | open a read-only file-restore mount / list |
| `GET /mounts/{id}`, `GET /mounts/{id}/stream` | a mount's record with its output / SSE of its live output |
| `GET /mounts/{id}/ls?path=`, `…/download?path=` | browse dir / download a file |
| `DELETE /mounts/{id}` | close a mount (unmap + unmount) |
| `GET /orphans`, `DELETE /vms/{uuid}/backups?force=true` | list / prune orphans |
| `GET/POST /repositories`, `GET/PUT/DELETE /repositories/{repository}`, `PUT /repositories/{repository}/default` | repository CRUD + usage (`?vms=`); the trailing `/default` makes `{repository}` the default; writes need `config.admin` |
| `GET /vms/{uuid}/storage` | per-VM storage usage |
| `GET /jobs?status=&kind=&uuid=&since=&until=&limit=&cursor=`, `GET /jobs/{id}` | history, a page at a time, + detail |
| `GET /audit?actor=&action=&category=&since=&until=&limit=&cursor=`, `GET /audit/stream` | the audit log, a page at a time / SSE; needs `audit.read` |
| `GET /jobs/{id}/log`, `GET /jobs/{id}/stream`, `GET /jobs/stream` | log / SSE |
| `GET /metrics/{repositories,throughput,host,backups,…}` | JSON trend series (see §Metrics) |
| `GET /metrics/prometheus` | Prometheus/OpenMetrics text exposition |
| `GET /metrics/stream` | SSE push of fresh host/resource samples |
| `POST /jobs/{id}/cancel` | cancel a queued or running job (202; 404 unknown, 409 finished); needs `job.cancel` |
| `POST /cleanup?force=` | apply retention (dry-run default) |
| `GET /hostkeys`, `GET /hostkeys/pending`, `POST /hostkeys/scan`, `POST /hostkeys/confirm|reject` | SSH host-key trust |
| `GET /ssh-key` | public key nc-backup logs in to hypervisors with (`null` when none) |

Status codes: `POST` → 409 on duplicate key; `PUT` replaces (404 if absent);
`DELETE` → 204 (404 if absent); missing parent → 404; post-splice validation
failure → 422. VM uuids and `rotation`/`chain` components are validated at the
boundary (malformed → 422); catalog re-checks path components before touching
disk. A request body with a field its model does not declare is a 422, as is a
`run_at` that is not ISO 8601 text (a number of seconds, an empty string and
`null` included) or not in the future.

---

## 11. Client CLI

`nbctl <command>` — a standalone tool (`python -m nc_backup.cli` also
works); default target: local API, admin bundle auto-loaded. Global flags:
`-v/--verbose`, `--raw`, `-t/--table`,
`--no-commands`, `--url`, `--cert/--key/--cacert`,
`--server-cert`, `--insecure`, and `--config` (the API config file, default
`/etc/ncubed/nc-backup/api/config.yaml`; used only by `pki`/`tls` commands).

Commands: `health`, `status`, `config get/set`, `tls init`, `pki init`,
`ssh-key init` (local), `ssh-key show`,
`clusters|hypervisors|vms list/get/add/update/rm`, `domains`, `backup`
(`--level`, `--follow`), `verify` (`--rotation`, `--chain`, `--follow`),
`locate`, `hostkeys scan/list/pending/confirm/reject`,
`jobs list/get/log/stream/cancel` (`cancel` takes several ids), `events`,
`audit` (`--actor`, `--action`, `--category`, `--since`, `--limit`),
`backups list/get/rm`, `mounts list/open/get/ls/download/stream/close`,
`restore` (see below), `cleanup`,
`orphans list/prune`, `storage`,
`gateway servers add/list/rm`, `gateway config drift/set`.

- `gateway config drift|set` runs **on the gateway host** over the enrollment
  bundles (no CLI→gateway HTTP transport): `drift` compares the fleet-settable
  paths across servers; `set` applies one patch with the same
  validate-everywhere / apply / verify semantics as `POST /fleet/config` and
  requires an explicit `--servers` list.

- `backup <uuid> --follow` triggers then streams the job in one command
  (`POST /vms/{uuid}/backup`); `verify` supports `--follow` the same way.
  `backup <uuid> --at` schedules a one-off and `backup <uuid> <uuid>…` queues
  one backup per VM (`POST /schedules/oneoff/batch`); neither takes `--follow`.
- `restore <uuid>` takes the chain (`--rotation`, `--chain`, `--repository`,
  `--until`), the target (`--target-cluster`, `--target`, `--mode`,
  `--redefine`, `--start`) and what the restore changes: `--pool`, `--disk-pool DEV=POOL`
  and `--disk DEV` (repeatable), `--name`, `--domain` with `--account` or
  `--project`, `--offering`, `--template`, and
  `--nic N[=bridge:NAME|network:NAME][,ip=ADDR][,keep-mac]` (repeatable; N
  counts from 1, a NIC not named is left out). `--check` asks
  `POST …/restore/check` and exits 1 when the restore is refused.
  `--list pools|rbd-pools|bridges|networks|domains|owners|offerings|templates|source`
  prints what the target offers, or what the restore point holds, and exits.
  `restore <uuid> <uuid>…` queues one restore per VM with the same options
  (`POST /restores/batch`) and takes no `--name`, `--check` or `--list`.
- A VM's `threshold` in `vms add/update` bodies accepts human sizes (`"1MB"`);
  the client converts it to bytes before the (bytes-only) API. `hostkeys
  confirm/reject` accept fingerprints, `--host`, or `--all`.
- On a TTY the streamed progress bar is pinned to the bottom line and refreshes
  in place (log lines scroll above); off a TTY the bar frames are dropped for a
  clean capture.

---

## 12. Notifications

`notifications = {enabled, provider}`. The provider is a discriminated union on
`type`; the first is **Jira Service Management** (`jira_service_management`, the
OpsGenie successor) with `api_key` (secret) — posted to the JSM Ops
integration-events API (`https://api.atlassian.com/jsm/ops/integration/v2/alerts`,
GenieKey auth). The service
sends **failure alerts only** — a backup job that fails, or a scheduled backup
that can't start. `enabled: true` with no provider is rejected; secrets are
masked in API responses.

Alerts are gated on **successive failures per VM** (the streak increments on each
failed backup and resets on success): an alert fires on every failure once the
streak reaches `warning_threshold` (default **2**, so a single transient failure
is not alerted) and escalates to `critical_priority` at `critical_threshold`
(default **5**; `null` never escalates). `critical_threshold` must be ≥
`warning_threshold`. When the job history is unavailable the streak can't be
counted, so it fails open: every failure alerts at warning priority.

---

## 13. Operational gotchas & rationale

The sharp edges that shaped the design — worth knowing before changing this
behaviour.

### Storage-view speed (NFS / GIL / IOPS)

- The per-VM storage breakdown is O(files) `stat` calls across the whole backup
  volume. On NFS / spinning disks each `stat` is a round-trip, so a full walk
  takes seconds to minutes. **Never walk it in-band on a request:** offloading to
  threads doesn't save you, because many stat-churning threads still starve the
  single asyncio event-loop thread under the GIL (the SSE feed and async
  endpoints stall) and flood the volume's IOPS against running backups.
- Hence: one single-threaded background walker (`RepositoryCache`) serves a cached
  snapshot; an mtime-keyed cache skips re-`stat`ing completed (immutable) chains;
  a walk is triggered on a timer + (debounced) on `job.finished`. The view is
  slightly stale (`vms_as_of`); `?refresh=true` forces a walk.
- The **free-space guard** deliberately uses `statvfs` (df-style, O(1)) plus the
  in-memory reservation sum — **not** a directory walk — so it stays cheap even
  as the volume fills.

### QEMU / libvirt authentication

- **qemu+ssh:** two separate auth surfaces. The libvirt/virsh connection reads
  `keyfile=` from the URI (added by `augment_uri`; host keys: see above), but
  **virtnbdbackup's own paramiko session ignores the URI** — so the ssh login
  user (`--ssh-user`, from the URI's userinfo) and key (`--ssh-private-key`, from
  the qemu-ssh dir) are passed explicitly (needs virtnbdbackup ≥ 2.47). Both
  must line up or the data copy fails while discovery succeeds.
- **Host keys are refused until confirmed.** A newly added hypervisor's key sits
  in the pending store; every connection to it fails with an actionable
  `HostKeyUnverified` until an admin confirms — this is intended, not a bug.
- **qemu+tls:** the libvirt **control** channel authenticates by client cert —
  every `qemu+tls://` URI is auto-given `?pkipath=<root>/api/qemu-tls`, and that dir
  must contain `clientcert.pem`/`clientkey.pem`/`cacert.pem`. The **data** channel
  is unchanged: virtnbdbackup's paramiko session still uses ssh (key from
  the qemu-ssh dir), and since a `+tls` URI's username is a libvirt identity (not
  the ssh login), the ssh user must be given in the URI's userinfo —
  `qemu+tls://root@{fqdn}/system` — to be passed as `--ssh-user`.
- **Two independent TLS domains** that are easy to conflate: the control-plane
  mTLS PKI (`api/pki` + `tls/`) secures the API, while the qemu-tls dir
  secures the libvirt connection to hypervisors. Different CAs, different files.

### Dirty bitmaps & checkpoints (the "Bitmap already exists" trap)

- Incrementals rely on qcow2 **dirty bitmaps** paired with libvirt
  **checkpoints**. If a checkpoint is deleted with `--metadata` (libvirt forgets
  it but the qcow2 bitmap stays), the bitmap is **dangling** — and the next full
  fails hard with `Bitmap already exists: virtnbdbackup.0`.
- Recovery therefore deletes checkpoints **without** `--metadata` (so libvirt
  drops the bitmap too), then removes any *remaining* `virtnbdbackup.*` bitmap
  directly — live via QMP `block-dirty-bitmap-remove` (no downtime) or offline
  via `qemu-img bitmap --remove`. It also empties virtnbdbackup's checkpoint
  store so a stale definition can't fail the next full's *redefine*
  (`missing or broken bitmap`). Net: zero leftover `virtnbdbackup.*` bitmaps.
- **qcow2 v2 images cannot store persistent bitmaps** → incrementals are
  impossible; only `copy` works. The classifier surfaces this with a hint
  (convert to qcow2 v3, or set the VM `type: copy`). **Raw disks** likewise have
  no bitmaps and are always full-copied.
- A **broken last non-skipped backup** (failed/cancelled/interrupted) makes the chain suspect,
  so the next run starts a fresh full in a new chain folder rather than layering
  an increment on possibly-corrupt state. A job with `chain_intact` is not
  broken: a cancelled incremental whose leaf checkpoint was reverted, or a
  failed or cancelled RBD incremental that removed its own snapshots and files.

### Concurrency & liveness

- The per-hypervisor cap is acquired **before** the global `max_workers` slot, so
  a backup queued behind a busy hypervisor doesn't hold a worker slot and starve
  other hypervisors.
- `cannot acquire state change lock` (a stale libvirt block job) is auto-remediated
  once: `domjobabort` (keeping the chain) then retry.
- The AppArmor NBD-socket denial is a recognised failure signature with a hint —
  it fails the job rather than hanging.
- `scratch_dir` is **shared** (not namespaced per VM), so it is only cleaned when
  no other job is running; concurrent jobs must tolerate each other's fleecing files.

### Restore & data safety

- A restore's `output_path` must **never** be the live VM's storage — restores
  reconstruct into a separate path and, by default, define an isolated
  `{name}-restored` domain rather than overwriting the original.
- A file-restore **mount is read-only end to end**: `virtnbdmap`'s COW overlay
  absorbs any writes and the filesystems are mounted `-o ro`, so browsing/​
  downloading never mutates the backup `.data` files. The user-supplied browse
  path is confined to the mount root (traversal + escaping-symlink guard).
- An increment below the VM's `threshold` writes nothing and ends **`skipped`**,
  not `succeeded` — don't treat `skipped` as "a backup was taken".

---

## 14. Durability invariants

- SQLite (`history.db` in the state dir) holds operational history (job records +
  the audit log + pending one-off backup requests) and a copy of the
  configuration that the config file can rebuild (§4). Catalog, restore, delete, and
  storage are filesystem-derived — losing/deleting `history.db` still lets you
  browse, restore, and delete backups (recreated empty at next boot); only
  run/audit history and any not-yet-fired one-off backups are lost (recurring
  schedules come from config, but the next due times must be rebuilt).
  API startup requires a usable history database for audit and scheduling.
  A corrupt database blocks startup. An unavailable metrics database only
  affects derived data.
- Backups for a UUID **missing from config** still list (as orphans); config only
  enriches names/labels.
- Per-job logs on disk and virtnbdbackup's own logfiles survive DB loss.
- A running job found at boot is marked `interrupted`; a queued backup is taken up again (§6).
- **Schema versioning** (`history.db` + `metrics.db`, shared
  `store.open_versioned`): `PRAGMA user_version`, no migration library. A
  fresh DB executes the store's full current `_SCHEMA` directly; existing DBs
  upgrade through a **bounded window** of `_MIGRATIONS` deltas (a
  schema-equivalence test guards drift between the two). The window is kept
  finite by squashing: old deltas fold into `_SCHEMA` and the baseline floor
  rises — a DB older than the floor is recreated from `_SCHEMA` (it only holds
  derived data, per the invariants above; the config comes back from its file). A DB *newer* than the running build
  is refused with a clear error (fail closed; a downgraded binary never runs
  against an unknown schema).

---

## 15. Deployment

- Ships as a Docker image (`Dockerfile`) bundling the pinned virtnbdbackup 2.58
  `.deb` + `libvirt-clients` + `qemu-utils`; entrypoint runs `both` / `api` / `gateway`.
  TEMPORARY, only while https://github.com/abbbi/virtnbdbackup/pull/336 is
  open: the image builds that `.deb` from a pinned commit of our fork instead
  (upstream's unreleased 2.59 with the pull request's `--chunk-size`), with
  `deploy/virtnbdbackup-deb.sh`. Revert once the pull request is merged or
  declined, and the release fails a restore that did not write a disk, as
  the fork does: `start` boots what virtnbdrestore reports as restored.
- Or install the package (`pip install .`) and run `serve-api` / `serve-gateway`.
- `scripts/Makefile` builds a lab on a throwaway machine or CI runner, each
  part by its own target (`make -C scripts help`):
  - `hypervisor`: libvirt/qemu with guest VMs exercising the backup paths, SSH
    to `root@localhost`, and the example configs
    (`scripts/hypervisor-api-config.yaml`, `hypervisor-gateway-config.yaml`).
    virtnbdbackup is the image's: the lab reads the `Dockerfile`'s pins and
    installs that release, or builds that commit of the fork.
  - `ceph`: a single-node Ceph cluster (MicroCeph snap; loop-file OSDs, or the
    disks in `CEPH_OSD_DISKS`) with an RBD-backed guest, and a separate pool +
    cephx user for CloudStack primary storage.
  - `cloudstack`: a CloudStack 4.23 management server and its database in two
    containers (official packages, unprivileged), admin API keys from
    `cloudstack-env`, the admin's password replaced by a random one kept in
    the management server's container, on the management network: the containers' Docker
    network on bridge `cloudbr0`, which agents reach directly, so the server
    sees the address each agent's certificate is for.
    `cloudstack-zone` adds a disabled zone with one KVM host and the
    CloudStack Ceph pool as primary storage. The KVM host is the guest
    hypervisor `cs-kvm` (`cloudstack-guest`), a nested-KVM VM on the bridge:
    the agent reconfigures libvirt and AppArmor and replaces
    `netfilter-persistent` with `ufw`, which stays inside the guest.
    `cloudstack-vm` enables the zone and runs a CloudStack VM, `cs-lab`, on
    the Ceph primary storage: CirrOS registered as a direct-download template
    (the KVM host downloads it, so no secondary storage or system VMs) on an
    L2 network (no virtual router). It also trusts nc-backup's key on the KVM
    host and the host's key for nc-backup and libvirt, and installs `rbd` there.
    The Ceph pool and its offering carry the storage tag `ceph`.
    `cloudstack-qcow` runs the same VM on the host's other primary storages:
    `cs-nfs` on an NFS export of the KVM host to itself (tag `nfs`), and
    `cs-local` on its local storage (enabled on the zone, a
    `storagetype=local` offering). Both take the plain qcow2 template: only an
    RBD pool needs the gzipped one, as the agent extracts every download into
    RBD.
    `cloudstack-tls` sets up TLS to the KVM host as described under SSH
    authentication: libvirt listening, `/etc/pki/qemu`, and nc-backup's
    certificate in `<root>/api/qemu-tls`.
    `scripts/lab.sh cloudstack_exec <command>` runs a command in a private mount
    namespace that resolves the KVM host's name and links `/etc/pki/libnbd` to
    that certificate, as the image does, leaving this machine as it is.
- `tests/lab` runs against the lab, as root, for the parts named in
  `NC_BACKUP_LAB` (`qcow`, `ceph`, `nbd`, `ssh`, `cloudstack`); the rest are
  skipped. `cloudstack` runs under `cloudstack_exec` and reaches the KVM host
  as one `qemu+tls` hypervisor with `nbd_tls`. For each primary storage it
  matches the VM by UUID and name through the API. `cs-lab` is backed up with
  rbd over ssh and restored next to itself. `cs-nfs` and `cs-local` get a full
  and an incremental with virtnbdbackup; stopped in CloudStack, the VM has no
  domain and a backup is refused; after a start the next incremental continues
  the chain; one more, with the VM paused, is verified and restored as files
  into the VM's own pool, equal to its disk. Each VM is also restored into
  CloudStack in every mode: as a volume, as a new VM that starts, and in place
  of the stopped VM's disk. The lab's VMs have 1 GiB root disks for that.
  `cloudstack-env` prints two key pairs: those of the `nc-backup` role, which
  the tests give nc-backup, and the admin's, with which a test stops, starts
  and removes VMs.
- `.github/workflows/lab.yml` runs the `qcow`, `ceph` and `cloudstack` parts in
  separate jobs, each with its `tests/lab`.

---

## 16. Out of scope

- Cross-server backend clustering (backends stay independent; the gateway
  aggregates read-models at the access layer only).
- Live cross-cluster migration handling beyond UUID-keyed storage.
- Automatic expiry of orphaned backups (pruned manually today).
