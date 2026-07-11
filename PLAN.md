# Plan: nc-backup as a scheduling service with a FastAPI + mTLS control plane

## Context

Today `nc-backup` is a stateless CLI (`main.py`) invoked by `/etc/cron.d`. Cron decides *when*; the script matches VMs to the current minute (`croniter.match`), runs `virtnbdbackup` (native or via the `ghcr.io/abbbi/virtnbdbackup` container) concurrently, cleans old backups, and pings OpsGenie. VMs are identified by name and pinned to a single host (`hosts[].vms[]`), and backup/checkpoint paths are keyed by host+name.

Goal: a **long-lived service** that owns scheduling, is managed over a **FastAPI HTTP API** with **client-certificate (mTLS)** auth, keeps **YAML as the source of truth**, and supports a future multi-server dashboard. New domain requirements from the user:

- **Cluster model:** you add a *cluster*, add *hypervisors* to it, then define the *VMs that can run on the cluster* (a VM is not pinned to one hypervisor).
- **UUID identity:** VMs are identified by their **libvirt domain UUID**, so backup + checkpoint state survives a VM moving between hypervisors in the cluster.
- **Restore** VMs via the API, including from a specific browsed backup point.
- **Manual full / incremental** runs for a specific VM, on demand.
- **One job per VM at a time** (backups *and* restores mutually exclusive per VM).
- **Browse** available backups per VM and **delete / restore** from them.
- **Storage info:** free/total space on the backup volume, and used space per VM.
- **Cancellable jobs**, torn down cleanly on the hypervisor so a later backup can start.

Locked decisions: internal scheduler; API reads+writes YAML; **single transport — HTTPS with mandatory uvicorn-native mTLS, a self-bootstrapping PKI (first boot generates CA + server + admin certs), and admin-only+localhost cert issuance; no plain-HTTP, no Unix socket** (revised twice from the original optional-TLS plan; see Transport & mTLS approach); strict one-job-per-VM (**reject with 409**); **clean-break** new schema (no back-compat with the flat `hosts:` format); restore behavior **configurable per request**. Engineering calls I've made: domain discovery via **`virsh`** (`libvirt-clients`, already needed for recovery) rather than the compiled `libvirt-python` binding — see dependency policy; storage keyed by **UUID**.

## Dependency policy

Keep external dependencies minimal; prefer stdlib and tools already present. Consequences threaded through the plan:
- **Plain `uvicorn`** (not `uvicorn[standard]`) — SSE runs over h11; no uvloop/httptools/websockets/watchfiles/dotenv.
- **Hand-rolled SSE** via a Starlette `StreamingResponse` emitting `text/event-stream` — no `sse-starlette`.
- **SQLite via stdlib `sqlite3`** — no ORM / async-sqlite driver. Schema evolution via a `PRAGMA user_version` migration runner (ordered steps applied at startup), not a migration framework — the DB is a single history table with YAML as the source of truth, so Alembic/SQLAlchemy would be overkill.
- **`APScheduler` (3.11.x, pin `>=3.11,<4`)** is a deliberate dependency for scheduling — an `AsyncIOScheduler` on the service's event loop gives robust cron triggers plus **misfire grace + coalescing** (handling windows missed while the service was down), which a hand-rolled loop doesn't. (4.x is an incompatible async rewrite — avoid.) Our 5-field cron strings feed `CronTrigger.from_crontab(schedule, timezone=UTC)` unchanged; **caveat**: standard cron / croniter treat *both* day-of-month **and** day-of-week set as **OR**, but APScheduler ANDs all fields — so a cron validator (below) rejects schedules that set both, keeping semantics unambiguous. `croniter` stays (rotation-period math + validation).
- **Discovery + recovery via `virsh`** (`libvirt-clients`), consolidating on one tool and avoiding the compiled `libvirt-python` (which needs headers and lags on new Python). `libvirt-python` is a documented fallback only if `virsh` output parsing proves brittle.
- **`httpx2`** (httpx v2) is the single HTTP client (API client CLI now; notification-provider calls in new code later) — also what Starlette's `TestClient` uses, which avoids its httpx-1 deprecation warning; `requests` stays only for the untouched legacy `main.py`. `pydantic` is transitive via FastAPI, not an added dependency.

## Data model (clean break)

New YAML shape (replaces the flat `hosts:` list):

```yaml
clusters:
  - name: cluster-a
    hypervisors:
      - name: hv101
        fqdn: hv101.example.com
        uri: "qemu+ssh://root@{fqdn}/system"   # libvirt connection; {fqdn} substituted. qemu+tcp/qemu+tls/authfile all valid. Drives both discovery and virtnbdbackup --uri
        nbd_ip: 10.0.0.101        # optional; --nbd-ip, falls back to fqdn
        nbd_tls: false            # optional; append --tls for encrypted NBD transport
    vms:
      - uuid: 550e8400-e29b-41d4-a716-446655440000   # stable identity
        name: FW02                                    # last-known display name (informational)
        type: auto                                    # auto | copy (default backup level)
        compress: true
        raw: false                                    # include raw (non-qcow2) disks (--raw)
        disks: []                                     # target dev names to back up; empty = all
        schedule: "* * 2,15 * *"
        rotation: "0 0 1 * *"
```

Pydantic v2 models: `Cluster`, `Hypervisor` (incl. `uri`/`nbd_ip`/`nbd_tls`), `Vm`, `RetentionPolicy`, `NotificationsConfig` + provider union, plus grouped sections `SystemConfig` (`ssh_dir`, `max_workers`), `BackupConfig` (`dir`, `retention`), `RunnerConfig` (runner commands), `NotificationsConfig`, `ApiConfig`, `SchedulerConfig`, and `clusters` under `AppConfig`. `Vm.uuid` is the primary key; `name` is informational and refreshed from libvirt at run time.

Connection is **per-hypervisor** (a `uri` template driving both `python3-libvirt` discovery and virtnbdbackup `--uri`), while the runner command is **global per backup server** — the backup server always manages hypervisors remotely, so the same virtnbdbackup/virtnbdrestore invocation applies to all of them.

**Storage keyed by UUID** (survives hypervisor moves; cluster is *not* in the path, so a VM moving clusters keeps its history under one root):
- per-VM root: `{backup_dir}/{uuid}/`
- backups: `{backup_dir}/{uuid}/{rotation}/{chain}/` — `rotation` is the rotation-cron period; each **chain** (a full + its increments) is its own folder named by the full's timestamp, so a period can hold **multiple chains**.
- checkpoints: `{backup_dir}/{uuid}/checkpoints/`  (virtnbdbackup `--checkpointdir`, per-VM; tracks the *current* chain — a new full resets it — so incrementals continue even after the domain is redefined on a new host)

### Chains

The engine decides full-vs-incremental itself (rather than virtnbdbackup's empty-folder heuristic) and picks the chain folder (`jobs._resolve_chain`): a **new full → a new chain folder** when full/copy is requested, for `copy` VMs, when the rotation period has no chain yet, or when the VM's **last job was broken** (failed/cancelled/interrupted — chain suspect); otherwise it **continues the latest chain** (incremental). This lets a broken chain be superseded by a fresh full *without* discarding the earlier chain's good restore points — multiple chains coexist in one rotation period.

### Retention

`RetentionPolicy` = `{count: int≥1, unit: rotations | days | weeks | months}`, set top-level (`AppConfig.backup.retention`, **default `{count: 2, unit: months}`**) and optionally overridden per VM (`Vm.retention`); `AppConfig.retention_for(vm)` resolves the effective policy (VM override else global; explicit **`None` = keep forever**). The unit must be explicit — the legacy bare-int-months form is no longer accepted.

Cleanup operates on whole **chain folders** per VM (each chain is self-contained, so deleting one never orphans an incremental — chain-safe by construction):
- `unit: rotations` — keep the newest `count` chains, delete older.
- `unit: days|weeks|months` — delete chains whose start is older than `now − count·unit` (months = calendar months; weeks = 7·days). Age is read from the chain-folder's timestamp name, falling back to mtime if unparseable.

Safety invariant: never delete the newest **functional** chain — a chain holding at least one completed `.data` file — so a VM always keeps one *restorable* backup even under an aggressive policy. A newer chain left by a crashed run that never completed a backup is worthless for restore and does **not** shield the older good chain; it is deleted like any other victim.

**Implemented (as built), `catalog.apply_retention(uuid, count, unit, now=…, delete=…)`:**
- **Automatically after every successful backup** (`JobManager._apply_retention`, run while the per-VM lock is still held, so it can't race another job for that VM). `retention_for(vm) is None` → no-op.
- **On demand** via `POST /api/v1/cleanup` (**dry run by default**; `?delete=true` acts) and `client cleanup [--delete]`. Sweeps every configured VM, skips VMs with a running job (reported in `skipped_busy`), and **leaves orphans untouched** (prune those explicitly). `delete=False` returns the would-be victims for preview.

### Orphaned VMs (as built)

A VM is identified by UUID and its backups live at `{backup_dir}/{uuid}/` independent of config. When a VM is **removed from config** (or its whole **cluster** is deleted), the backups are not discarded and not left invisible — they become **orphans**:

- On delete: config is persisted first, then the disk phase **trims to the newest functional chain** (same invariant as retention — a crashed never-completed chain is dropped, not kept) and writes `{uuid}/meta.json` = `{name, cluster, raw, deleted_at}` so the orphan keeps a display name. A VM with no backups on disk produces no orphan.
- Orphans stay **listable** (`GET /orphans`), **restorable** (explicit `target_hypervisor`; `meta.json` supplies the name + `raw`), and **prunable** (`DELETE /vms/{uuid}/backups?force=true` removes everything). They are **never touched by retention** — an orphan has no config to carry a policy — so they persist until pruned.
- New catalog primitives: `vm_dirs`, `write_meta`/`read_meta` (atomic; corrupt → None), `trim_to_newest_chain`, `delete_vm_dir` (refuses the reserved `state/` job-DB dir), `list_orphans`. `{backup_dir}/state/` is reserved at the top level.

### Notifications (pluggable)

`AppConfig.notifications` = `{enabled: bool, provider: <provider> | None}`. The provider is a **discriminated union on `type`** (a `NotificationType` enum); the first/primary provider is **Jira Service Management** (`jira_service_management` — the successor to OpsGenie, which is phased out) with fields `api_key` (secret), `region` (us/eu). New providers (PagerDuty, Slack, webhook, …) drop in by adding a model + enum member and widening the union. `enabled: true` with no provider is rejected. Provider secrets are declared per-model (`secret_fields` classvar) and masked by `redacted_dict`. The service sends **failure alerts only** through this config (not the legacy OpsGenie calls, which stay only in `main.py`).

> **Heartbeat removed (as built).** The original plan carried a scheduler heartbeat (`heartbeat_name` field + a periodic ping job); it has been dropped. Notifications now fire in exactly two cases: a backup **job that fails**, and a **scheduled backup that can't even start** (see *Scheduled-submission failures* below). There is no `heartbeat_name` field and no heartbeat job.

## Current behavior to preserve / refactor (all in `main.py`)

- `get_vm_backup_rotation` (`main.py:31`) — rotation-folder date via croniter. Keep; accept `now`.
- `execute_vm_backup` (`main.py:93`) — command builder. **Refactor:** the runner prefix is no longer auto-detected (drop the `shutil.which` → hard-coded `docker run` fallback at `main.py:112-124`); it comes from the configurable `backup_command` template (below). Target host + domain name come from libvirt discovery, not static config; output/checkpointdir keyed by UUID; `--level` becomes an explicit parameter (manual full/inc overrides the VM's `type`); `--start-domain` becomes an explicit config flag (previously auto-added only in docker mode, `main.py:139-140`). Per-VM disk controls: `raw` → `--raw` (include raw disks — but **raw disks are always full-copied, never incremental**: dirty bitmaps are qcow2-only, so `--raw` disks are re-copied in full on every full backup and excluded from the incremental delta chain); `disks` (include list) → realized as `--exclude` of the complement (virtnbdbackup's `--include` is single-disk while `--exclude` takes a list), the complement computed from `discovery.list_disks`.
- `dispatch_vm_backups` / `ThreadPoolExecutor` (`main.py:156`) — reuse for concurrent fan-out, but per-VM locking now lives in `JobManager`.
- `cleanup` (`main.py:240`) — walk `{backup_dir}/{uuid}/{rotation}/{chain}` (skipping the `checkpoints/` subdir) instead of `{host}/{name}`; accept `now`; apply the resolved `RetentionPolicy` per VM over **chain folders** (count-of-chains or age-by-unit), honoring the keep-the-newest-chain safety invariant.
- `register` (`main.py:296`) — scan every hypervisor across all clusters into `known_hosts`. Keep as CLI + expose via API.
- OpsGenie alert/heartbeat (`main.py:191`/`220`) — unchanged *in the legacy CLI*. The service instead sends via a new `notifications.py` (provider-based, JSM), driven by `AppConfig.notifications`.

**Time blocker:** `date`/`year`/`month`/`day` are module globals set at import (`main.py:20-28`). A long-running process freezes time at startup — make these per-run (`now: datetime = datetime.now(UTC)`) threaded through rotation, schedule matching, execution, and cleanup.

## Domain discovery (`virsh`)

New `nc_backup/discovery.py`: given a VM UUID and its cluster's hypervisors, query each hypervisor's configured `uri` (`{fqdn}` substituted) with `<virsh_command> -c <uri> domname <uuid>` (and `domstate`), returning `(hypervisor, current_domain_name, state)` for the host that currently defines the domain (`DomainNotFound` if on none, `DomainAmbiguous` if on more than one). `virsh` is invoked via the configurable `runner.virsh_command` so it runs with the same privilege as the runner (e.g. `sudo virsh` locally). Feeds the backup engine (which host, which `--domain` name) and restore (default target hypervisor). Exposed as `GET /api/v1/vms/{uuid}/location` + `client locate <uuid>`. `libvirt-python` `lookupByUUIDString` is the fallback if `virsh` parsing is brittle.

## Target module layout

Small package at repo root (so `install.sh`'s `cp ${SCRIPT_DIR}/*` still bundles it):

- `nc_backup/engine.py` — pure backup/restore/cleanup logic, refactored for UUID keying, explicit `--level`, injected `now` and resolved host/name. Builds the command from the configurable `backup_command`/`restore_command` template (placeholder substitution + appended standard args). Every run starts in its own process group (`start_new_session=True`) so it's **addressable** for cancellation regardless of runner; docker templates additionally carry `--name nc-backup-{uuid}`. Output is consumed **line-by-line** via `Popen` (replacing the blocking `subprocess.run` at `main.py:145` that only returned the whole log at exit), so each line is emitted live to `JobManager` for streaming/storage; a best-effort parser extracts throughput/percent where virtnbdbackup prints it (no clean machine-readable progress exists, so parsing degrades gracefully to "lines only").
- `nc_backup/discovery.py` — `virsh`-based UUID → (host, name, state), using the hypervisor `uri`; also `list_disks` (parse `dumpxml` for `device='disk'` target names) to support per-VM disk selection.
- `nc_backup/recovery.py` — conservative hypervisor cleanup for a UUID: resolve host via discovery, `virsh domjobabort` (release the state-change lock), `virsh checkpoint-delete --metadata` any leftover `virtnbdbackup.*` checkpoint, remove the partial output dir and stale `/var/tmp/virtnbdbackup.*` socket/scratch. Idempotent; safe to call pre-flight. Deliberately does *not* touch qcow2 bitmaps (left to virtnbdbackup ≥2.30 auto-fallback-to-full).
- `nc_backup/catalog.py` — enumerate `{backup_dir}/{uuid}/{rotation}/{chain}` chains (ignoring the sibling `checkpoints/` dir; fs metadata: size, mtime, point count); per-chain detail via `virtnbdrestore -o dump` for the authoritative checkpoint points; delete a whole chain (self-contained, so no cross-chain orphaning).
- `nc_backup/storage.py` — `shutil.disk_usage(backup_dir)` for volume free/total; per-UUID used bytes by summing the VM's backup tree.
- `nc_backup/config.py` — Pydantic models, YAML load + **atomic write** (`tempfile` + `os.replace`), secret redaction.
- `nc_backup/jobs.py` — `JobManager`: per-UUID mutex covering **backup and restore**, live running registry, status (`queued`/`running`/`cancelling`/`cancelled`/`succeeded`/`failed`), a handle to each job's process group / docker container for **cancellation**, NBD-port allocator (pool from 20000, allocated per running job, freed on completion). Owns the **progress pub/sub**: as the engine yields captured output lines + parsed progress, they are (a) appended to the job's persisted log, (b) written to a bounded in-memory ring buffer, and (c) fanned out to any subscribed SSE streams via per-subscriber `asyncio.Queue`s.
- `nc_backup/store.py` — `JobStore` on **SQLite** (`{backup_dir}/state/jobs.db`, stdlib `sqlite3` behind a write lock): one row per job (`id`, `uuid`, `cluster`, `hypervisor`, `type` backup/restore, `level`, `status`, `started_at`, `ended_at`, `exit_code`, `bytes_total`, `error`, `progress_pct`, `commands` JSON) plus a `progress_snapshots` table for periodic samples. Full raw log stored per-job at `{backup_dir}/{uuid}/logs/{job_id}.log` (co-located with the VM, tailable; also virtnbdbackup's own `backup.<level>.<ts>.log` lands under the rotation dir). Provides filtered, cursor-paginated queries for global and per-UUID history. Schema versioned via `PRAGMA user_version` with an ordered migration runner at startup (so columns can be added later without losing an existing `jobs.db`). This is **operational history, not config** — YAML remains the config source of truth.
- `nc_backup/scheduler.py` — an **APScheduler `AsyncIOScheduler`** started in the `serve` lifespan: one `CronTrigger.from_crontab(vm.schedule, timezone=UTC)` per scheduled VM calling `JobManager.submit_backup` (which skips/409s a busy VM), with `misfire_grace_time` + `coalesce` so a window missed during downtime runs once on restart rather than storming. Rescheduled when the config changes (`PUT /config`). A scheduled run that fails to *start* (VM not on any configured hypervisor, ambiguous location, etc.) records a **`failed` job + fires the failure alert** (`JobManager.record_failed_submission`) rather than vanishing into the log — so a VM whose hypervisor was removed doesn't silently stop being backed up. `Vm.schedule`/`rotation` get a **cron validator** (config-time): parse-check + reject expressions that set both day-of-month and day-of-week (the OR/AND ambiguity above).
- `nc_backup/notifications.py` — provider-based failure alerts + heartbeat, driven by `AppConfig.notifications` (JSM first; `httpx`). No-op when disabled.
- `nc_backup/security.py` — client-cert extraction + authz dependency.
- `nc_backup/api.py` — FastAPI app + routers.
- `main.py` — thin CLI: keep `backup`, `cleanup`, `register`; add **`serve`** (uvicorn + scheduler).
- `nc_backup/client.py` — small **API client CLI** (httpx-based) for hand-testing the endpoints: `status`, `config get/set`, `clusters/hypervisors/vms` CRUD, `backup`/`restore` triggers, `jobs`/history list, job log/stream tail, `cancel`, catalog browse, storage. Exposed as `main.py client <cmd>`. **Built in lockstep with the API** — every endpoint's matching client command lands in the *same slice/commit* as the endpoint (never a separate later phase). By default prints a concise human-readable summary; global flags expose the wire:
  - `-v`/`--verbose` — print the underlying **API call** (method, full URL, request body when present) and the response status/timing. Headers are intentionally not printed.
  - `--raw` — print the **raw response body** verbatim (unformatted JSON / SSE bytes) instead of the pretty summary; composable with `-v`.
  - `--no-commands` — hide the executed-command lines that job detail/stream show by default.

  Talks to the **local API** for now; the interface reserves `--url`/`--cert`/`--key`/`--cacert` flags but **remote client-certificate auth is deferred** (not implemented yet) per request.

## Config additions

Top-level scalars are grouped into nested sections: **`system`** (`ssh_dir`, `max_workers`), **`backup`** (`dir`, `retention`), **`runner`** (the configurable virtnbdbackup/virtnbdrestore invocation), plus `notifications` / `api` / `scheduler` / `clusters`.

**Configurable runner** (global; default = system-installed binary). The engine appends the standard virtnbdbackup/virtnbdrestore arguments to whatever template is set. Placeholders `{backup_dir}`, `{ssh_dir}`, `{hostname}`, `{uuid}` are substituted so a docker template wires its own mounts and a `--name nc-backup-{uuid}` for cancellation:

```yaml
system:
  ssh_dir: /opt/ncubed/nc-backup/config/ssh
  max_workers: 4
backup:
  dir: /mnt/NFS/Backup
  retention: { count: 6, unit: months }   # omit → keep forever
runner:
  backup_command: "virtnbdbackup"       # default; or e.g. "docker run --rm -v ... --name nc-backup-{uuid} ghcr.io/abbbi/virtnbdbackup virtnbdbackup"
  restore_command: "virtnbdrestore"     # default; symmetric docker template allowed
  virsh_command: "virsh"                # discovery + recovery; run with the same privilege (e.g. "sudo virsh")
  start_domain: false                   # explicit; append --start-domain to backup runs
  scratch_dir: /var/tmp                 # passed as --scratchdir (fleecing data)
```
> Restore target **host and output location are specified per request** (no global default), so there is no `restore_dir` setting.

> Requires virtnbdbackup **≥ 2.30** so a broken bitmap chain auto-falls-back to a full backup — the self-heal the failure policy leans on.

```yaml
api:
  enabled: true
  host: "::"                  # HTTPS bind: "localhost" = 127.0.0.1 + ::1 loopback; "::" = all interfaces, dual-stack
  port: 8443
  admin_cn: nc-backup-admin   # the only cert allowed to issue client certs (and only from localhost)
  tls:                        # leave cert/key/ca/ca_key unset → first boot bootstraps them under dir
    dir: /etc/ncubed/backup/tls    # PKI location (default)
    server_names: []               # extra SANs for the auto-generated server cert
    cert:                          # (set all of cert+key+ca to supply your own PKI instead)
    key:
    ca:
    ca_key:                        # present → server-side issuance enabled (auto-generated by default)
  allowed_clients:            # CN/SAN allowlist for connecting clients; empty = any CA-signed cert (admin always allowed)
    - dashboard.ncubed.internal
  expose_commands: true       # include each job's executed commands in responses/stream (set false to quiet)
scheduler:
  enabled: true
  misfire_grace_time: 3600   # seconds a missed run may still fire late (coalesced) after downtime
```
> Scheduling is cron-trigger based (APScheduler), not polling — so there's no `poll_interval`. `SchedulerConfig` changes from `{enabled, poll_interval}` to `{enabled, misfire_grace_time}`.

## Transport & mTLS approach (REVISED v2 — as built)

> **Design change (supersedes the earlier socket+mTLS revision).** A brief two-transport model (local Unix socket + HTTPS) was **replaced** with a **single transport: HTTPS with mandatory mTLS**, plus a **self-bootstrapping PKI** and an **admin role**. The Unix socket is **removed** — "local" is now expressed by *the admin certificate + a loopback peer address*, which a socket (no cert) can't represent.
>
> 1. **First boot bootstraps a PKI** (`pki.bootstrap`, idempotent): if TLS isn't operator-supplied, generate a CA, a server cert (CN = hostname; SANs = hostname + loopback + `api.tls.server_names`), and an **admin** client cert (`CN = api.admin_cn`, default `nc-backup-admin`) under `api.tls.dir` (default `/etc/ncubed/backup/tls`). Keys `0600`, dir `0700`. Resolved paths are persisted to the config.
> 2. **Single HTTPS+mTLS listener** (`api.host`/`api.port`, default `:8443`), `ssl_cert_reqs=CERT_REQUIRED` — no plain HTTP, no socket.
> 3. **Roles:** `require_client` (global) allows the admin CN, or any CN/SAN in `api.allowed_clients` (empty = any CA-signed cert). `require_admin_local` (issuance only) requires the admin CN **and** a loopback peer address.

Implementation (`ca.py`/`pki.py`/`security.py`/`serve.py`), validated live + in `tests/test_ca.py`, `test_pki.py`, `test_security.py`, `test_mtls.py`:
- `ClientCertProtocol` (H11 subclass) injects the verified peer cert into the ASGI scope via a `scope` **property setter**; `peer_is_loopback` reads `scope["client"]`.
- **CA/leaf certs carry SubjectKeyIdentifier + AuthorityKeyIdentifier** — Python's `ssl` rejects a chain without them ("Missing Authority Key Identifier"), even though `curl` is lenient.
- Client (`httpx` v2) mTLS quirk: build one `ssl.SSLContext` (can't mix `verify=<cafile>` with `cert=`).

### Server-side client-cert issuance (DONE)

`POST /api/v1/clients` (`{cn, sans?, days?, authorize?}`) → **201** `{cn, cert, key, ca, authorized}` — generate-and-return via `ca.issue_client_cert` (uses the `cryptography` dep). **Admin-only and localhost-only** (`require_admin_local`): only the admin cert, from a loopback address, may call it. Guard: minting `cn == api.admin_cn` → **400**. `authorize: true` appends `cn` to `allowed_clients` and persists (removal → revocation; empty-allowlist caveat still applies). CLI: `client clients create --cn … [--san …] [--days N] [--authorize] [--out-dir DIR]`.

### Documentation note (for the README / ops docs)

> nc-backup serves its control-plane API over **HTTPS with mutual TLS only** — there is no plain-HTTP or Unix-socket access.
>
> - **First boot** generates its own PKI (CA, server certificate, and an **admin** client certificate) under `api.tls.dir` (default `/etc/ncubed/backup/tls`) if you haven't supplied your own. The admin bundle to keep safe is `admin.crt` + `admin.key` + `ca.crt` in that directory (private keys are `0600`). To use your own PKI instead, set `api.tls.cert`, `key` and `ca` (add `ca_key` to allow issuance).
> - **Every client must present a certificate** signed by the CA; unauthenticated connections are rejected at the TLS handshake. `api.allowed_clients` optionally restricts which CNs/SANs may connect (empty = any CA-signed cert); the admin certificate is always allowed.
> - **The local CLI just works** on the server host: `nc-backup client status` auto-loads the admin bundle from the default TLS dir and connects to `https://localhost:8443`.
> - **Remote clients** connect with `nc-backup client --url https://host:8443 --cert client.crt --key client.key --cacert ca.crt`. Because the self-signed server cert covers only the server's hostname, a remote client that reaches the host by another name/IP can pin the server cert (`--server-cert server.crt`) or skip server verification (`--insecure`); client-cert auth is still enforced either way.
> - **Issuing certificates** is restricted to the **admin certificate, from localhost**: `nc-backup client clients create --cn dashboard.ncubed.internal --out-dir ./certs`. Any other certificate, or the admin cert used remotely, is refused (403). Add `--authorize` to also add the CN to `api.allowed_clients`.
>
> **Issuing client certificates.** If you also set `tls.ca_key` (the CA's private key, kept `0600`), the server can generate client certificates for you: run `nc-backup client clients create --cn dashboard.ncubed.internal --out-dir ./certs` locally (admin cert + loopback only — refused over the network). It writes `dashboard.ncubed.internal.crt`, `.key` (mode `0600`), and `ca.crt`, ready to hand to that client. Add `--authorize` to also add the CN to `api.allowed_clients`.

## API surface (v1, all behind mTLS)

- `GET /health`; `GET /api/v1/status` — service/scheduler state, next matching runs, notifications-enabled flag.
- `GET /api/v1/config` (redacted) · `PUT /api/v1/config` — full replace, validated, atomic write, hot-reload scheduler.
- `GET /api/v1/config/{section}` · `PUT /api/v1/config/{section}` — view/replace one top-level section (`system`/`backup`/`runner`/`notifications`/`api`/`scheduler`/`clusters`). **Full write of that section** (spliced into the current config and the whole thing re-validated, so other sections' secrets are preserved); unknown section → 404, invalid value → 422. CLI: `config get [section]`, `config set [section] --json '…' | --file`.
- **Clusters/hypervisors/VMs CRUD** (each mutates YAML via the same atomic write + redaction as config; every mutation re-validates the whole `AppConfig` then persists):
  - `GET /api/v1/clusters` (list) · `POST` (add, 201) · `GET/PUT/DELETE /api/v1/clusters/{cluster}`
  - `GET/POST .../{cluster}/hypervisors` · `GET/PUT/DELETE .../{cluster}/hypervisors/{name}`
  - `GET/POST .../{cluster}/vms` · `GET/PUT/DELETE .../{cluster}/vms/{uuid}`
  - Semantics: `POST` → **409** on duplicate key; `PUT` replaces an existing item (**404** if absent); `DELETE` → 204 (404 if absent); missing parent cluster/hypervisor → 404. Uniqueness: cluster name; hypervisor name within its cluster; **VM `uuid` globally** (across all clusters). Bodies are the Pydantic models.
  - **Bulk VM add (as built):** `POST .../{cluster}/vms` accepts a **`Vm` or a list of `Vm`** — a batch is **all-or-nothing** (any uuid already existing anywhere, or repeated within the batch, → 409 naming the offenders; nothing is added).
  - **`DELETE .../{cluster}/vms/{uuid}` and `DELETE .../{cluster}` trim + orphan** the affected VMs' backups (see *Orphaned VMs* below), and **409** while any affected VM has a running job.
- **Domain discovery (as built):** `GET /api/v1/clusters/{cluster}/domains` — enumerate all libvirt domains across the cluster's hypervisors (`virsh list --all --uuid` + `domname`/`domstate`), each flagged `configured` (uuid already a VM) or not, with unreachable hypervisors reported in `errors`. Feeds the UI's "add VMs" picker. CLI: `client domains <cluster>`.
- `POST /api/v1/vms/{uuid}/backup` — **manual run**; body `{ "level": "full|inc|copy|auto" }` overrides the VM's default `type`. 409 if a job for `{uuid}` is running.
- `POST /api/v1/vms/{uuid}/restore` — a **restore job** (one-job-per-VM, streamed, cancellable). Body: `output_path` (**per request**, required — the restore location, never the live VM's storage), `rotation`+`chain` (which chain to restore from; default latest), `until` (point-in-time checkpoint), `target_hypervisor` (default: current owner via discovery, else the cluster's first), `mode` (`files_only` | `define` — default `define` = `-c -D`, not started), `redefine` (default false). **Isolated by default:** a `define` uses a non-conflicting name (`{name}-restored`) so the live VM is untouched; `redefine: true` defines under the original name. 409 if a job for `{uuid}` is running.
- **Backup catalog** (filesystem-derived — works without the DB):
  - `GET /api/v1/vms/{uuid}/backups` — list chains (newest first): `rotation`, `chain`, size, points, modified (fast, fs metadata).
  - `GET /api/v1/vms/{uuid}/backups/{rotation}/{chain}` — per-chain detail: file listing + `virtnbdrestore -o dump`.
  - `DELETE /api/v1/vms/{uuid}/backups/{rotation}/{chain}` — deletes a **whole chain** (self-contained, never orphans another chain). **Always requires `?force=true`** (409 otherwise; the UI gates it behind a force checkbox); also 409 if a job for the VM is running; 404 if the chain is absent.
- **Orphans (as built — VMs deleted from config, backups kept):**
  - `GET /api/v1/orphans` — on-disk `{uuid}` dirs in no cluster, enriched from each orphan's `meta.json` (last-known name/cluster, `deleted_at`). CLI: `client orphans list`.
  - `DELETE /api/v1/vms/{uuid}/backups?force=true` — **prune**: delete ALL of an orphan's backups incl. the `{uuid}` dir. 409 without force / for a configured VM / while a job runs; 404 if nothing on disk. CLI: `client orphans prune <uuid> --force`.
  - `POST /api/v1/vms/{uuid}/restore` also serves orphans — for an out-of-config uuid it **requires an explicit `target_hypervisor`** (searched across all clusters; 400 unknown, 409 if the name is ambiguous) and synthesizes a minimal `Vm` from `meta.json`.
- **Storage:** `GET /api/v1/storage` (volume total/used/free) · `GET /api/v1/vms/{uuid}/storage` (bytes used by this VM; also embedded in the backups listing).
- **Jobs & history** (backed by `JobStore`):
  - `GET /api/v1/jobs` — **global** history; filters `status`, `type`, `uuid`, `since`/`until`, cursor pagination (`limit`, `cursor`), newest-first.
  - `GET /api/v1/vms/{uuid}/jobs` — **per-resource** history for one VM (same filters/pagination).
  - `GET /api/v1/jobs/{id}` — job detail: metadata, final stats, latest progress snapshot, and the executed **`commands`** list (unless `api.expose_commands` is false).
  - `GET /api/v1/jobs/{id}/log` — stored log; `?offset=` byte/line cursor for incremental polling (fallback for non-SSE clients).
  - `GET /api/v1/jobs/{id}/stream` — **SSE** live stream: replays buffered progress/log then follows to completion; for an already-finished job, streams the stored log and closes. Emits `command` events (separate from `line`/`status`) unless `api.expose_commands` is false.
  - `GET /api/v1/events` — **SSE** global event stream (`job.queued`/`job.started`/`job.progress`/`job.finished`) for a dashboard live view across all resources.
- `POST /api/v1/jobs/{id}/cancel` — request cancellation; 202, job → `cancelling` then `cancelled` (see below).
- `POST /api/v1/cleanup?delete=true|false` · `POST /api/v1/register` — mirror CLI.

Bodies reuse the Pydantic models.

## Concurrency & safety

- `JobManager` holds a **per-UUID lock**; a backup, a manual full/inc, and a restore for the same VM are mutually exclusive. Scheduler skips locked VMs; manual API calls get **409** with the running job's id.
- NBD ports allocated per running job from a pool (dynamic host resolution means the old per-host static port scheme no longer fits).
- Backup/restore stay `subprocess`-based (commands unchanged aside from UUID paths + explicit `--level`), offloaded off the event loop.

### Backup failure handling & recovery

Same-domain concurrency is unsupported by virtnbdbackup (state-change lock), so a leftover lock/checkpoint from a prior failure blocks the next run. Policy:

- **On failure** (non-zero exit, not a cancel): run `recovery.recover(uuid)` (conservative cleanup above) to clear the lock/checkpoint, then send the failure alert via the configured notifications provider. State recorded as `failed`.
- **Pre-flight on next start:** when a scheduled or manual backup starts for a VM whose last job `failed`, run `recovery.recover(uuid)` first so it begins from a clean state (virtnbdbackup ≥2.30 then auto-falls-back to full if the bitmap chain is broken).
- **Recover-again:** if that fresh backup also fails, recover once more and record/alert — bounded, no unbounded retry loop.

### Clean cancellation (hypervisor teardown)

Killing virtnbdbackup abruptly leaves a checkpoint + running NBD/qemu backup export on the hypervisor that blocks the next backup — so cancellation must let the tool tear itself down:

1. Mark job `cancelling`. Signal **SIGTERM** to the job's process group (`os.killpg`) — runner-agnostic: for a foreground `docker run`, the client forwards SIGTERM to the container's PID 1. virtnbdbackup traps this and cleans up its checkpoint/NBD export on the hypervisor itself.
2. Wait a bounded grace period. If it exits, mark `cancelled`, delete the partial output dir, free the NBD port, release the per-UUID lock.
3. If it doesn't exit, escalate to **SIGKILL** on the process group (and, if the template carried `--name nc-backup-{uuid}`, best-effort `docker kill` that name since SIGKILL of a detached-ish docker client won't stop the container), then call **`recovery.recover(uuid)`** (the same conservative cleanup: `domjobabort` to release the lock, `checkpoint-delete --metadata`, remove partial output + stale socket/scratch). Record whether cleanup succeeded in the job record.

Either way the per-UUID lock releases, so a later backup can start clean. Restore jobs cancel the same way (partial output removed; a partially defined domain is left flagged in the job record for operator attention).

### Executed-command visibility

For transparency (and so the UI/CLI can show *exactly what ran*), each job records an ordered **`commands`** list — every external command it executes: discovery `virsh` probes, the `virtnbdbackup`/`virtnbdrestore` runner, and recovery `virsh` calls. Each entry is `{phase, argv}` (phase ∈ `discovery`/`backup`/`restore`/`recovery`), argv as a **list** (the CLI joins it for display).

- **Separate from output.** The per-job log stays pure tool stdout/stderr; commands live in the structured `commands` field and, on the SSE stream, as their **own event type** (`{"type":"command","data":{phase,argv}}`, distinct from `line`/`status`) so a client can show/hide them independently. (Finished-job replay emits recorded commands, then the stored output.)
- **Capture.** `discovery`/`recovery` record the argv they run via a recorder the `JobManager` passes in; the runner argv is already known at submit. Stored as a `commands` JSON column on the job row (added by a `user_version` migration — validates that mechanism).
- **Exposed in** `GET /jobs/{id}` detail (not the lean `GET /jobs` list).
- **Default on**, with two independent switches: server config `api.expose_commands` (default `true`; `false` omits commands from responses + stream) and a client `--no-commands` flag (default shows them).
- **Secrets:** any `--password`/secret-ish flag is scrubbed from argv before storing/returning.

## Packaging / deploy

- Dependencies (see **Dependency policy**): `fastapi`, `uvicorn` (plain), `httpx2`, `apscheduler`, `croniter`, `PyYaml`; `pydantic` is transitive via FastAPI; SSE is hand-rolled and SQLite is stdlib with a `user_version` migration runner (no `sse-starlette`, no ORM/Alembic). `requests` stays in `requirements.txt` only, for the legacy `main.py`. Declared in `pyproject.toml` (runtime + `dev` extra) with `requirements.txt` mirroring for deploy. `install.sh`: `apt install libvirt-clients` (`virsh` for discovery + recovery) + `virtnbdbackup` (≥2.30) plus pip deps, create `config/tls/`, install/enable systemd unit, keep `register`.
- Add `deploy/nc-backup.service` (systemd `Type=simple`, `ExecStart=… main.py serve --config-file /etc/ncubed/backup/config.yaml`, `Restart=on-failure`).
- Update `README.md`: replace the cron section with service + mTLS cert-generation + the new cluster/UUID config; keep/adjust restore/verify docs to reference the API.

## Verification

**Real hypervisor (dev):** `scripts/setup-hypervisor.sh` turns a machine into a libvirt/qemu hypervisor with guest VMs exercising the different backup paths (offline `copy`, multi-disk full/incremental, `--raw`), authorizes a remote `qemu+ssh` key, grants passwordless sudo for the `sudo virtnbdbackup/virsh` runner, and writes a unified nc-backup config. Used to prove backups run end-to-end against real `virtnbdbackup`.

**Automated tests (devcontainer, no hypervisor assumed): stub virtnbdbackup/virtnbdrestore, monkeypatch discovery.**

1. **Certs:** generate throwaway CA + server + client certs with `openssl`.
2. **Mock execution:** temp `backup_dir`; stub `virtnbdbackup`/`virtnbdrestore` scripts on `PATH` (echo + exit 0) so engine paths run end-to-end; monkeypatch `discovery` to return a fake `(host, name, state)` so no real libvirtd is needed.
3. **Scheduler:** APScheduler builds a `CronTrigger` per scheduled VM; when it fires, `submit_backup` runs and a job appears in `GET /api/v1/jobs` with UUID-keyed paths; a busy VM is skipped; a missed window coalesces to a single run (misfire grace). Test with a near-immediate cron + a fake/short-interval trigger.
4. **One-job-per-VM:** start a (slow-stub) job, fire a second backup + a restore for the same UUID → both **409**; different UUID → allowed.
5. **Manual level:** `POST /vms/{uuid}/backup {level:"full"}` → stub receives `--level full`.
5a. **Configurable runner:** set `backup_command` to a template with placeholders + a marker arg; assert the launched argv is the substituted template followed by the appended standard args (`--uri`, `--output {backup_dir}/{uuid}/{rotation}/{chain}`, `--checkpointdir {backup_dir}/{uuid}/checkpoints`), and that `start_domain: true` appends `--start-domain`. Default (unset) resolves to the bare `virtnbdbackup` binary.
6. **Cancellation:** start a slow-stub backup (stub sleeps, traps SIGTERM), `POST /jobs/{id}/cancel` → job → `cancelling` → `cancelled`, stub received SIGTERM (native: whole process group; docker path exercised via a stub `docker` that forwards `stop`), partial output removed, port freed, lock released, and a subsequent backup for the same UUID starts. Separately assert SIGKILL escalation path triggers the libvirt-cleanup call (monkeypatched).
6a. **Failure recovery:** stub `virtnbdbackup` exits non-zero → job `failed`, `recovery.recover` invoked (assert `domjobabort`/`checkpoint-delete` stubs called), failure alert sent via the notifications provider (mock). Next start for that UUID runs recovery pre-flight; a second failure triggers one more recovery, no loop.
6b. **Connection config:** per-hypervisor `uri` with `{fqdn}` is substituted into both `virsh -c <uri>` (discovery) and the launched `--uri`; `nbd_tls: true` appends `--tls`; `--nbd-port` is unique per concurrent job.
7. **Catalog + delete:** seed chain folders under `{backup_dir}/{uuid}/{rotation}/{chain}` (alongside `checkpoints/`+`logs/` dirs listing must ignore); `GET .../backups` lists them newest-first; detail invokes stub `virtnbdrestore -o dump`; `DELETE` without `?force=true` → 409; with force → 204 (404 once gone); 409 while a job is active. Restore: stub `virtnbdrestore` + explicit `target_hypervisor` → 202 job (kind `restore`) → `succeeded`.
7a. **Retention:** seed dated chain folders; `unit: rotations` keeps the newest N chains; `unit: months|weeks|days` deletes by age at a fixed `now`; per-VM override beats the global; the newest chain is never deleted; `retention_for` returns the override else global else None.
7b. **Chains:** engine starts a new chain folder for a full/copy/first-in-period/last-broken, and continues the latest chain otherwise (`_resolve_chain`); multiple chains coexist in one rotation period.
8. **Storage:** `GET /api/v1/storage` returns disk_usage numbers; per-VM used bytes match the seeded tree size.
8a. **Progress streaming + storage:** stub `virtnbdbackup` emits several lines over a few seconds; connect `GET /jobs/{id}/stream` (SSE) and assert lines arrive live in order, a late subscriber gets buffered-then-live replay, and after completion the full log is readable at `GET /jobs/{id}/log` and on disk. `GET /api/v1/events` receives `job.started`/`job.progress`/`job.finished`.
8c. **Executed commands:** a job's `commands` list captures the runner argv (+ discovery/recovery), tagged by phase; `GET /jobs/{id}` includes it and the stream emits distinct `command` events; `api.expose_commands: false` (and client `--no-commands`) suppress them; a `--password` argument is scrubbed.
8b. **History (global + per-resource):** run several jobs across two UUIDs (mix of success/fail/cancel); `GET /api/v1/jobs` returns all newest-first with working `status`/`type`/`since` filters + cursor pagination; `GET /api/v1/vms/{uuid}/jobs` returns only that VM's; restart the service and confirm history persists (SQLite) and the SSE stream of a finished job still replays its stored log.
9. **mTLS boundary:** curl without cert → TLS failure; with `--cert/--key/--cacert` → 200; non-allowlisted CN → 403.
10. **Config round-trip:** create cluster → add hypervisor → add VM via API; confirm YAML updated atomically, `GET` reflects it, scheduler reloads.
11. **pytest:** engine time-injection + UUID path construction; discovery selection (one/none/multiple hosts); catalog dependency analysis; httpx-driven API tests using the generated certs.

## Build order (incremental, review-friendly)

**API-first, vertical slices.** A running server (`main.py serve`) and the client CLI (`main.py client …`) exist from **step 1**, so every later step is exercised and judged for usability immediately over the wire — not at the end. Each step adds one feature end-to-end (module → endpoint → **matching client command** → tests) in a single commit — the CLI is never deferred, so every new endpoint is hand-drivable the moment it lands, and `-v`/`--raw` let you inspect the exact API call and raw response. Each step is a self-contained reviewable commit with its own tests and leaves the tree working. Early iteration runs over **plain localhost HTTP**; mTLS enforcement is a deliberate late hardening step (step 10), matching the deferred client-cert decision — but the flagged peer-cert-extraction risk is spiked out-of-band up front so it's known early. The legacy cron CLI (`backup`/`cleanup`/`register`) stays callable throughout and is reconciled at cutover. Branch off `main`; commit per step; pause for review after each.

1. **Walking skeleton — server + client CLI.** Create `nc_backup/` package, add deps, pytest. Minimal FastAPI `app` with `GET /health` + `GET /api/v1/status` (stub), `main.py serve` running uvicorn on **plain localhost HTTP**, and `client.py` (`main.py client status`). Minimal config read (just `backup_dir`). *Review by* `main.py serve` then `main.py client status` returning live data. From here on there's always something to poke at.
2. **Config API.** Full `config.py` Pydantic models (grouped system/backup/runner + notifications/api/scheduler + clusters/hypervisors/vms), YAML load, atomic write, redaction. Whole + per-section `GET/PUT /api/v1/config[/{section}]` + `client config get/set [section] --json/--file`; rewrite `config.example.yaml`. *Review by* reading and editing config (whole and per-section) over the wire + parse tests.
3. **Clusters/hypervisors/VMs CRUD.** A `clusters` router in `api.py` (nested CRUD per the API surface) reusing `_persist` + `redacted_dict` + whole-config re-validation; `client clusters|hypervisors|vms list|get|add|update|rm`. Enforce uniqueness (cluster name; hypervisor name within cluster; VM uuid globally) with 409/404 as specified. *Review by* building a whole config from the CLI (add cluster → add hypervisor → add VM), confirming GET reflects it and it round-trips to the YAML on disk.
4. **Manual backup + live progress (the core moment).** `engine.py` (command templates, UUID paths, explicit `--level`, injected `now`, line-by-line `Popen`) run against a **stub `virtnbdbackup`**; minimal `jobs.py` (per-UUID lock, threadpool, in-memory registry, live log buffer, SSE pub/sub); a placeholder host resolver (first hypervisor). Endpoints `POST /vms/{uuid}/backup`, `GET /jobs`, `GET /jobs/{id}`, SSE `GET /jobs/{id}/stream`, `POST /jobs/{id}/cancel`; `client backup/jobs/stream/cancel`. *Review by* triggering a backup, watching it stream, cancelling it — end-to-end feel with no hypervisor.
5. **Real discovery.** Replace the placeholder resolver with `discovery.py` (libvirt UUID → host/name/state); add `client vms {uuid} locate`. *Review via* selection tests + smoke against the libvirt you install.
6. **Persistent history + events.** `store.py` (SQLite) behind `JobManager`: `GET /jobs` history with filters + pagination, `GET /vms/{uuid}/jobs`, `GET /jobs/{id}/log`, SSE `GET /api/v1/events`; empty-DB recreation + orphaned-job-at-boot; `client history`. *Review by* browsing global + per-VM history that survives a restart.
7. **Catalog + storage + restore.** `catalog.py`, `storage.py`, restore path in `engine.py`. `GET /vms/{uuid}/backups`(+detail via `virtnbdrestore -o dump`), `DELETE` (force-cascade), `GET /api/v1/storage` + per-VM, `POST /vms/{uuid}/restore`; `client backups/restore/storage`. *Review by* browse→restore→delete, and the DB-loss check (delete `jobs.db`, confirm catalog still works).
8. **Scheduler.** `scheduler.py` — APScheduler `AsyncIOScheduler` in the `serve` lifespan: a `CronTrigger` per scheduled VM → `submit_backup` (skip-locked), misfire-grace + coalesce, rescheduled on config change; heartbeat job; `status` shows next run times. *Review by* a schedule that fires automatically, and a missed window coalescing to one run on restart.
9. **Recovery + failure handling.** `recovery.py` (idempotent `domjobabort` + `checkpoint-delete --metadata` + socket/scratch cleanup) + `notifications.py` (provider-based alerts/heartbeat); wire the failure policy (recover-on-failure, pre-flight-if-last-failed, recover-again) and the SIGKILL-escalation cleanup on cancel. *Review by* forcing a stub failure and observing recovery + a notification (mock).
10. **Transports + mTLS hardening (DONE).** `security.py` + reworked `serve.py`: serve a **local Unix socket** (no cert) **and** an **HTTPS listener with mandatory mTLS** (`ssl_cert_reqs=CERT_REQUIRED`, CA) simultaneously; `ClientCertProtocol` peer-cert extraction (property-setter seam) + `require_client` allowlist; client CLI defaults to the socket and gains real `--cert/--key/--cacert` for `--url`. No plain-HTTP TCP. Peer-cert extraction spiked first; CA-trust-only fallback documented. *Reviewed via* `tests/test_mtls.py` + live curl/client with/without/wrong client cert → 200/refused/403, and socket access with no cert.
11. **Cutover + deploy.** Reconcile/retire the legacy cron CLI (`backup`/`cleanup`/`register` parity via the engine), `deploy/nc-backup.service`, `install.sh` (deps, tls dir, systemd), `README.md` rewrite. *Review via* the full end-to-end verification against stubs, then real `virtnbdbackup`.

Each step ships the slice of the verification section its feature covers; the full end-to-end pass runs at step 11.

> **Status (as built).** Steps 1–10 are implemented and covered by the pytest suite (and exercised live against a stub hypervisor). Added **beyond the original plan** since: the **retention engine** (`catalog.apply_retention`, auto-after-backup + `POST /cleanup`), **orphaned-VM** handling (trim-on-delete, `/orphans`, prune, orphan restore), **domain discovery + bulk VM add**, **scheduled-submission failure alerts**, **heartbeat removal**, **default retention = 2 months**, and the management web UI (the earlier standalone `webui/` prototype was folded into **`nc_backup/management/`** and the `webui/` directory removed). The transport is single **HTTPS + mandatory mTLS** (the Unix-socket variant in step 10's text was superseded — see *Transport & mTLS approach (REVISED v2)*).
>
> A subsequent **review/hardening pass** (2026-07) fixed the BackupServerConfig re-validation bug that broke config mutation on a real server, added a config write lock, compound history-pagination cursors, scratch-dir-safe recovery, awaited cancel escalation, SAN guards on cert issuance, event-loop offloading + bounded SSE/job memory, concurrent discovery probes (`runner.discovery_timeout`), a wall-clock `runner.job_timeout`, generic secret redaction, and split `api.py` into `nc_backup/routers/`. Step 11 landed as: README rewrite, unified `config.example.yaml`, regenerated `requirements.txt`, and `deploy/nc-backup.service` + `deploy/nc-backup-ui.service`; (an `install.sh` remains future work). A later packaging pass (2026-07) removed the legacy cron CLI and `requirements.txt`, moved the package to a `src/` layout, and added the Docker image (`Dockerfile` + `deploy/docker-entrypoint.sh`).

## Durability & DB-loss resilience (invariant)

The SQLite DB is **only** operational job history/progress — never the source of truth for what backups exist. Maintained invariants:

- **Catalog, restore, delete, and storage are filesystem-derived**, reading `{backup_dir}/{uuid}/...` (+ `virtnbdrestore -o dump`) and the YAML config — never the DB. If `jobs.db` is deleted/corrupted, you can still browse, restore, and delete available backups.
- The catalog enumerates on-disk `{backup_dir}/{uuid}/` directories directly, so backups for a UUID **missing from config** still list (flagged "orphaned/unknown"); config only enriches with names/cluster labels.
- DB loss costs only run history + live streaming of past jobs; per-job logs on disk (`{backup_dir}/{uuid}/logs/`) and virtnbdbackup's own per-run logfiles remain for partial reconstruction.
- On startup, if `jobs.db` is absent it is recreated empty (no crash); a running/interrupted job found orphaned at boot is marked `interrupted`.
- A verification step asserts this: delete `jobs.db`, confirm `GET .../backups`, restore, and delete still function.

## Web UI (as built, now part of the package)

The dashboard lives in **`nc_backup/management/`** (it started as a standalone `webui/` prototype, since folded in and the prototype directory removed). `management/app.py` is a small Starlette app that serves the static frontend (`management/static/`, vanilla JS — no build step) and **reverse-proxies `/s/{server}/api/*` to one or more backup servers over mTLS**, holding each server's client cert (the browser can't). It sits behind its own authentication (none/local/OIDC), imports `nc_backup.config.AppConfig` and serves its JSON schema at `/ui/schema` so the config forms are generated from the pydantic models (no schema endpoint on the backup API, nothing duplicated). Covers dashboard/clusters/VMs/storage/jobs/config, the orphans + retention-cleanup flows above, a live cron editor for schedule/rotation, and a light/dark theme toggle. See `nc_backup/management/README.md`.

## Out of scope (future)

- Central multi-server aggregation across backup servers (the single-server web UI prototype above exists; cross-server rollup does not).
- Live cross-cluster VM migration handling beyond UUID-keyed storage.
- Moving config to a database (YAML stays source of truth).
- Automatic expiry of **orphaned** backups (today orphans are pruned manually; a global "orphans older than N" sweep is a possible addition).
