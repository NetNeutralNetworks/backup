# nc-backup — Architecture & design decisions

This document explains **why** `nc-backup` is built the way it is: the motivating
problem, the load-bearing design decisions and their rationale (including
rejected alternatives), the module layout, and what is deliberately out of scope.

It is the companion to **[SPEC.md](SPEC.md)**, which is the source of truth for
*what* the system does — its behaviour, interfaces, config reference, and API
surface. Where this document would restate behaviour, it points to SPEC instead.

---

## 1. Context & motivation

`nc-backup` began as a stateless CLI (`main.py`) invoked by `/etc/cron.d`: cron
decided *when*, the script matched VMs to the current minute, ran `virtnbdbackup`
concurrently, pruned old backups, and pinged OpsGenie. VMs were identified by
**name and pinned to a single host**, and backup/checkpoint paths were keyed by
`host + name`.

That model broke down against the real requirements:

- VMs live on **clusters** and can migrate between hypervisors, so host+name
  identity loses a VM's history the moment it moves.
- Operators need **on-demand** backups/restores, **browsing** of what exists,
  **cancellation**, **storage reporting**, and a **dashboard** — none of which a
  fire-and-forget cron script can offer.
- A cron script freezes time at import and has no memory of past runs.

So `nc-backup` was rewritten as a **long-lived service** that owns scheduling,
is driven by an HTTP API, and keeps YAML as the source of truth. The domain
model is described in [SPEC §2](SPEC.md); the decisions that shaped the rewrite
follow.

---

## 2. Load-bearing design decisions

Each of these is a constraint the rest of the system is built around. Changing
one is a large change, not a tweak.

- **VM identity is the libvirt domain UUID, not host+name.** Backups and
  checkpoints are keyed by UUID (`{backup_dir}/{uuid}/…`), and the cluster is
  *not* in the path — so a VM keeps one continuous history across hypervisor and
  even cluster moves. This is the single decision most of the storage layout and
  discovery logic exists to serve.

- **Internal scheduler, not cron.** The service runs its own cron triggers
  (APScheduler) on its event loop, giving misfire-grace + coalescing for windows
  missed during downtime — behaviour a stateless cron line can't provide.

- **YAML is the source of truth; SQLite is only operational history.** The API
  reads and writes the one YAML config atomically. The database holds job
  history/progress and *never* records what backups exist — see the durability
  invariant (§6). This keeps config human-editable and git-friendly, and makes
  DB loss non-catastrophic.

- **Clean-break schema.** The flat `hosts:` format was dropped outright (no
  back-compat) in favour of the `clusters → hypervisors + vms` model. Carrying
  the old shape forward would have forced host-pinned identity to survive
  alongside UUID identity.

- **Single transport: HTTPS with mandatory mTLS.** No plain HTTP, no Unix
  socket. "Local" is expressed as *the admin certificate from a loopback peer
  address*, not as a socket that carries no identity. See §5 for how this
  decision evolved.

- **Strict one-job-per-VM.** A backup, a manual full/inc, and a restore for the
  same UUID are mutually exclusive; contention is **rejected with 409**, never
  queued silently. virtnbdbackup's per-domain state-change lock makes concurrent
  same-domain operations unsafe, so the constraint is enforced in-process rather
  than discovered as a failure.

- **Restore behaviour is per-request, isolated by default.** Target hypervisor
  and output location are supplied per restore (no global `restore_dir`), and a
  `define` restore uses a non-conflicting name so the live VM is untouched
  unless `redefine: true` is given.

- **Discovery & recovery via `virsh`, not `libvirt-python`.** See §3.

- **Authorization is by certificate identity.** The admin is a certificate CN
  (`api.admin_cn`), not a user record; `allowed_clients` grants *access* but no
  admin rights. Config edits and destructive backup operations are gated on this
  — see [SPEC §5 “Admin-only configuration & backups”](SPEC.md).

---

## 3. Dependency policy

The guiding rule is **keep external dependencies minimal — prefer the stdlib and
tools already present.** The consequences are threaded through the whole design,
so the rejected alternatives matter:

- **Plain `uvicorn`, not `uvicorn[standard]`.** SSE runs over h11; we don't pull
  in uvloop/httptools/websockets/watchfiles/dotenv.
- **Hand-rolled SSE** via a Starlette `StreamingResponse` emitting
  `text/event-stream` — no `sse-starlette`.
- **SQLite via stdlib `sqlite3`**, no ORM. Schema evolution is a `PRAGMA
  user_version` migration runner (ordered steps at startup), not Alembic/
  SQLAlchemy — the DB is a single history table with YAML as the source of
  truth, so a migration framework would be overkill.
- **`APScheduler`, pinned `>=3.11,<4`.** A deliberate dependency: an
  `AsyncIOScheduler` on the service loop gives robust cron triggers plus misfire
  grace + coalescing that a hand-rolled loop wouldn't. **4.x is an incompatible
  async rewrite — avoid.** Caveat worth knowing: standard cron/croniter treat
  day-of-month **and** day-of-week both-set as **OR**, but APScheduler **ANDs**
  all fields — so a config-time validator rejects schedules that set both,
  keeping semantics unambiguous. `croniter` stays for rotation-period math.
- **Discovery + recovery via `virsh`** (`libvirt-clients`), consolidating on one
  tool already needed for recovery and avoiding the compiled `libvirt-python`
  binding (which needs headers and lags on new Python releases). `libvirt-python`
  is a documented fallback only if `virsh` output parsing proves brittle.
- **`httpx2`** (httpx v2) is the single HTTP client (API client CLI now,
  notification providers later) — also what Starlette's `TestClient` uses.
  `pydantic` is transitive via FastAPI, not an added dependency.

---

## 4. Module layout & responsibilities

The package lives under `src/nc_backup/`. Responsibilities (see the code and
[SPEC §3](SPEC.md) for detail):

- `config.py` — Pydantic v2 models, YAML load + **atomic write** (`tempfile` +
  `os.replace`), secret redaction. The service-level file carries both the
  backup server and the management UI sections.
- `engine.py` — pure backup/restore/cleanup logic: builds the command from the
  configurable `runner` templates, UUID-keyed paths, explicit `--level`,
  injected `now`. Runs each job in its own process group (`start_new_session`)
  so it's **addressable for cancellation** regardless of runner, and consumes
  output **line-by-line** for live streaming.
- `discovery.py` — `virsh`-based UUID → `(hypervisor, name, state)` using each
  hypervisor's `uri`, plus disk enumeration for per-VM disk selection.
- `recovery.py` — conservative, idempotent hypervisor cleanup after a
  failure/cancel (`domjobabort`, `checkpoint-delete --metadata`, stale
  socket/scratch removal). Deliberately never touches qcow2 bitmaps.
- `catalog.py` — filesystem-derived backup catalog: enumerate chains, per-chain
  detail (`virtnbdrestore -o dump`), delete a chain, retention, orphan handling.
- `storage.py` — volume free/total (`shutil.disk_usage`) and per-UUID used bytes.
- `mount.py` — read-only file-restore mounts: maps a chain to `/dev/nbdN`,
  mounts its filesystems, reaps idle mounts.
- `jobs.py` — `JobManager`: the per-UUID mutex, live job registry, NBD-port
  allocation, cancellation handles, and the **progress pub/sub** feeding the
  persisted log, an in-memory ring buffer, and SSE subscribers.
- `store.py` — `JobStore` on SQLite (operational history only; `user_version`
  migrations).
- `scheduler.py` — the APScheduler `AsyncIOScheduler`; one cron trigger per
  scheduled VM; reloads on config change; records + alerts on scheduled runs
  that can't even start.
- `notifications.py` — provider-based failure alerts (Jira Service Management
  first), driven by config; no-op when disabled.
- `security.py` — mTLS peer-cert extraction + the authorization dependencies
  (`require_client`, `require_admin`, `require_admin_local`, `is_admin`).
- `ca.py` / `pki.py` — CA + leaf issuance and the self-bootstrapping PKI.
- `api.py` + `routers/` — the FastAPI app and feature routers.
- `client.py` — the API client CLI (`client …`), built in lockstep with the API.
- `management/` — the Starlette web UI gateway: serves the static SPA and
  reverse-proxies to backup servers over mTLS behind its own auth. See
  [SPEC §5 “Web UI authentication”](SPEC.md).

---

## 5. Transport & mTLS design evolution

The transport model was **revised twice**, and the history explains the final
shape:

1. *Original:* optional TLS over plain HTTP.
2. *First revision:* a two-transport model — a local Unix socket (no cert) for
   local admin, plus an HTTPS+mTLS listener for the network.
3. *Final (as built):* a **single transport — HTTPS with mandatory mTLS** — plus
   a **self-bootstrapping PKI** and an **admin role**. The Unix socket was
   removed: "local" is now expressed as *the admin certificate + a loopback peer
   address*, which a certless socket cannot represent. Collapsing to one
   transport removed a whole class of "which listener am I on" ambiguity from
   the authorization logic.

Consequences that are easy to trip over (kept here because they're the *reasons*
behind non-obvious code):

- uvicorn doesn't expose the peer cert in the ASGI scope, so `ClientCertProtocol`
  (an H11 subclass) injects the verified cert via a `scope` **property setter** —
  a minimal seam that avoids reimplementing uvicorn's request loop.
- CA/leaf certs must carry SubjectKeyIdentifier + AuthorityKeyIdentifier —
  Python's `ssl` rejects a chain without them even though `curl` is lenient.
- The httpx client must build a single `ssl.SSLContext` (it can't mix
  `verify=<cafile>` with `cert=`).

The resulting authorization roles and cert-issuance flow are specified in
[SPEC §5](SPEC.md).

---

## 6. Durability invariant (DB loss is survivable)

A deliberate architectural invariant: **the SQLite DB is only operational job
history — never the source of truth for what backups exist.** Catalog, restore,
delete, and storage are all filesystem-derived (reading `{backup_dir}/{uuid}/…`
plus `virtnbdrestore -o dump` and the YAML config), so deleting or corrupting
`jobs.db` costs only run history and live replay of past jobs — you can still
browse, restore, and delete backups. Backups for a UUID missing from config
still list, as **orphans**. See [SPEC §14](SPEC.md) for the full guarantees.

---

## 7. Out of scope (future)

- **Central multi-server aggregation.** The single-server web UI exists; a
  cross-server rollup across backup servers does not.
- **Live cross-cluster migration handling** beyond UUID-keyed storage.
- **Config in a database.** YAML stays the source of truth.
- **Automatic expiry of orphaned backups.** Orphans are pruned manually today; a
  global "orphans older than N" sweep is a possible addition.
- **Per-user roles in the web UI.** The gateway presents one non-admin cert for
  all browser users; finer-grained UI roles would require a per-user cert or a
  role model (see the admin-cert decision in §2).
