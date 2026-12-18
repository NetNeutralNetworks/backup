# nc-backup — Architecture & design decisions

This document explains **why** `nc-backup` is built the way it is: the motivating
problem, the load-bearing design decisions and their rationale (including
rejected alternatives), the module layout, and what is deliberately out of scope.

It is the companion to **[SPEC.md](SPEC.md)**, which is the source of truth for
*what* the system does — its behaviour, interfaces, config reference, and API
surface. Where this document would restate behaviour, it points to SPEC instead.

---

## 1. Context & motivation

`nc-backup` is a **long-lived service**: it owns scheduling, is driven by an HTTP
API, and keeps its configuration editable as YAML. A stateless, cron-driven CLI is the
obvious simpler shape; three of its properties are unworkable here, and each maps
to a decision in §2:

- **Host-pinned, name-based identity** (backup paths keyed by `host + name`)
  loses a VM's history the moment it migrates between hypervisors. Identity is
  the **libvirt domain UUID** instead.
- **Cron as the scheduler** can't recover windows missed while the machine was
  down, and a per-invocation script freezes time at import. The scheduler is
  **internal and long-lived** instead.
- **A fire-and-forget script** has no memory of past runs and offers no on-demand
  runs, browsing, cancellation, storage reporting, or dashboard. The system is an
  **HTTP-driven service with persisted history** instead.

The domain model is described in [SPEC §2](SPEC.md); the load-bearing decisions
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

- **Backups are pulled, not pushed.** The service runs `virtnbdbackup` as a
  local subprocess and pulls changed blocks from the hypervisor over two outbound
  channels — a libvirt control channel (`qemu+ssh://` / `qemu+tls://`) and an NBD
  data channel (`--nbd-ip`/`--nbd-port`) — landing the data on the backup server
  under `{repository.dir}/{uuid}/…`. Because the data channel's port is opened by
  qemu on the hypervisor, it is probed there for a listener immediately before
  launch and swapped for a free one if taken.
  The hypervisor exposes an NBD export and
  pushes nothing; no agent or daemon runs on it. A consequence worth relying on:
  verify, dump, and file-mount read the local backup files and need no hypervisor
  or NBD at all.

- **One backup server per site; many servers federated at the edge, not
  aggregated.** A single server already spans multiple clusters and hypervisors
  (the schema below), so one deployment covers a whole site. Multiple
  sites/datacenters run one server each — each with its own config, PKI, and local
  storage — and the gateway reaches any of them over per-server
  mTLS (`gateway.servers`). Federation is at the access layer only:
  there is no cross-server backend clustering or rollup (see §7).

- **Internal scheduler.** The service runs its own cron triggers (APScheduler)
  on its event loop. Because they run in-process, they share the live config and
  job state and get misfire-grace + coalescing — a window missed while the
  machine was down still fires once on restart instead of being lost, and a run
  that would collide with an in-flight job for the same VM is skipped rather than
  stacked.

- **The config is YAML and a database row, kept the same.** A change is stored
  in SQLite and written to the YAML file in one step; at start an edited file
  is taken over and a missing one is written from the database. The database
  also holds job history/progress and *never* records what backups exist — see
  the durability invariant (§6). This keeps config human-editable and
  git-friendly, and makes the loss of either copy non-catastrophic.

- **One canonical config schema (`clusters → hypervisors + vms`).** The schema
  mirrors the real topology — a cluster owns hypervisors, and VMs float across
  them — which is what makes UUID identity and cross-hypervisor scheduling
  expressible in the first place. Supporting a single shape (rather than several
  config formats) keeps validation and every atomic read-modify-write
  unambiguous and simple to reason about.

- **Single transport: HTTPS with mandatory mTLS.** No plain HTTP, no Unix
  socket. "Local" is expressed as *the admin certificate from a loopback peer
  address*, not as a socket that carries no identity. See §5.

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

- **Authentication is by certificate identity; authorization is permission-based
  and enforced at the backend.** The API accepts exactly three client
  certificates, with fixed common names, all minted by `nbctl pki init`:
  `admin` (`nc-backup-admin`), `gateway` (`nc-backup-gateway`), and `metrics`
  (`nc-backup-metrics`). Each identity resolves to a *role* → a set of
  *permissions*, and every route requires a specific permission. The `admin` cert
  is a break-glass superuser; the `metrics` cert holds only `metrics.read` (the
  `/api/v1/metrics/*` router); the web UI (`ui` cert) conveys each browser user's
  role to the backend as a **channel-bound signed assertion** (the gateway signs
  with its `ui` Ed25519 key, the backend verifies against that connection's peer
  cert and honors it only from the `ui` peer — a `ui` cert with no valid
  assertion is rejected, no read-only fallback). This keeps the security boundary
  at the API — the gateway authenticates users and mints assertions, but grants
  nothing the backend's role model doesn't. See
  [SPEC §5 “Permissions & roles”](SPEC.md) and §5 below.

- **Ceph RBD disks are backed up on the hypervisor, not from the backup
  server.** `virtnbdbackup` skips network disks, so a VM on RBD gets snapshots
  and `rbd export-diff`. `rbd` runs on the hypervisor over the existing SSH
  channel and the diff streams back through it: the backup server holds no Ceph
  key and needs no route to the Ceph network. The key is read from the libvirt
  secret into a root-only file on the host for the length of one command. The
  chain keeps the `.data` file naming, so catalog, retention and storage views
  are engine-agnostic; only the chain marker says which engine wrote it.

---

## 3. Dependency policy

The guiding rule is **keep external dependencies minimal — prefer the stdlib and
tools already present.** The consequences are threaded through the whole design,
so the rejected alternatives matter:

- **`uvicorn` + `uvloop`, not the full `uvicorn[standard]`.** `uvloop` is added
  for event-loop throughput under many concurrent SSE streams (`serve.py` sets
  `loop="auto"`, so it degrades to plain asyncio if ever absent). We deliberately
  do **not** pull the rest of `[standard]` — `httptools` in particular, because
  the mTLS listener runs a subclass of uvicorn's h11 `H11Protocol`
  (`ClientCertProtocol`, §5) to reach the peer cert; switching the parser to
  `httptools` would force a second private-protocol subclass, re-expanding that
  seam. So the listener stays on h11 (a base uvicorn dependency), and we skip
  `websockets`/`watchfiles`/`dotenv` too.
- **SSE via FastAPI's native `EventSourceResponse`** (`fastapi.sse`, shipped in the
  FastAPI we already require) — a generator path operation whose yielded objects
  FastAPI encodes into `data:` lines. No third-party `sse-starlette` (it isn't an
  Encode/Starlette project); no hand-rolled framing.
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
- **`joserfc` for the user assertion, `authlib` only for OIDC.** The
  gateway→backend user assertion is a JWS signed/verified with `joserfc` — the
  RFC-strict JOSE library from authlib's author (which documents `authlib.jose`
  as the legacy path). It is secure-by-construction here: the algorithm allowlist
  is `["Ed25519"]` on both sides, typed `OKPKey` blocks algorithm-confusion, and
  claims validation is an explicit second step. Its only new transitive
  dependency is `cryptography`, already present. `authlib` stays solely as the
  OIDC Starlette client (FastAPI/Starlette ship no OIDC client).

---

## 4. Module layout & responsibilities

The package lives under `src/nc_backup/`. Responsibilities (see the code and
[SPEC §3](SPEC.md) for detail):

Top level — configuration, the app and its history store:

- `config.py` — Pydantic v2 models, YAML load + **atomic write** (`tempfile` +
  `os.replace`), secret redaction. Two per-service files, each with a shared
  `tls` section: the API file (`tls` + `backup_server`) and the gateway file
  (`tls` + `gateway`).
- `store.py` — `JobStore` on SQLite (operational history and the stored
  config; `user_version` migrations).
- `config_store.py` — keeps the stored config and the config file the same.
- `api.py` + `routers/` — the FastAPI app and feature routers.

`auth/` — who may call the API:

- `auth/security.py` — mTLS peer-cert extraction + the authorization dependencies
  (`require_client`, `require_admin`, `is_admin`). The server holds no CA key and
  issues nothing; it only *verifies* client certs against the CA cert.

`hypervisor/` — what is done on a hypervisor:

- `hypervisor/discovery.py` — `virsh`-based UUID → `(hypervisor, name, state)` using each
  hypervisor's `uri`, plus disk enumeration for per-VM disk selection.
- `hypervisor/recovery.py` — conservative, idempotent hypervisor cleanup after a
  failure/cancel (`domjobabort`, `checkpoint-delete --metadata`, stale
  socket/scratch removal). Deliberately never touches qcow2 bitmaps.
- `hypervisor/remote.py` — runs a command on a hypervisor (local execve, or ssh with the
  managed host keys); the one place that builds an ssh command line.
- `hypervisor/nics.py` — a domain's NICs: read from a definition, re-pointed in one for
  a restore, and the networks and bridges a host can connect them to.
- `hypervisor/console.py` — a domain's console, taken off an address that is one host's
  own when a copy is defined.
- `hypervisor/vmstate.py` — what a VM needs besides its disks (firmware, NVRAM, kernel,
  initrd, TPM state): where it lives on the hypervisor, the script that reads
  and writes it there, and its names in a chain. Pure.

`ceph/` — Ceph RBD commands, file format and mapper:

- `ceph/rbd.py` / `ceph/rbddiff.py` — Ceph RBD command construction with name validation,
  and the reader for `rbd export-diff` files, plain or zstd-compressed. Pure, like `jobs/engine.py`.
- `ceph/rbdmap.py` / `ceph/rbdmap_plugin.py` — maps an RBD chain to `/dev/nbdN` for file
  restores: nbdkit serves the diff files through a Python plugin, nothing is
  copied.

`jobs/` — running and scheduling backups, restores and verifies:

- `jobs/engine.py` — pure backup/restore/cleanup logic: builds the command from the
  configurable `runner` templates, UUID-keyed paths, explicit `--level`,
  injected `now`. Runs each job in its own process group (`start_new_session`)
  so it's **addressable for cancellation** regardless of runner, and consumes
  output **line-by-line** for live streaming.
- `jobs/rbd.py` — the Ceph RBD engine as a `JobManager` mixin: picks the engine
  from the VM's disks, snapshots under one freeze, streams `rbd export-diff`
  into the chain, keeps one anchor snapshot per image, verifies the files,
  and restores a chain into new images with `rbd import-diff`.
- `jobs/manager.py` — `JobManager`: runs a job's phases, cancels it, and drives
  failure recovery and retention. Mixins hold the rest, one concern each:
  `jobs/submit.py` (taking a job on and planning it), `jobs/gates.py` (the
  per-UUID mutex, NBD-port allocation and the concurrency slots, whose limits
  `jobs/slots.py` reads live), `jobs/events.py` (the **progress pub/sub**
  feeding the persisted log, an in-memory ring buffer, and SSE subscribers),
  `jobs/history.py` (the history DB and job logs), `jobs/metrics.py` (resource
  sampling, the coarse per-job summary, chain sizes and the `vm_state`
  read-model), `jobs/space.py` (the free-space estimate and guard) and
  `jobs/rbd.py`. `jobs/job.py` holds the `Job` they share; `jobs/errors.py`
  holds `JobConflict`/`JobError` as a leaf all can raise.
- `jobs/changes.py` — where a restored VM is to differ from the one backed up (name,
  owner, offering, a pool per disk, NICs) and which of that a mode takes.
- `jobs/scheduler.py` — the APScheduler `AsyncIOScheduler`; one cron trigger per
  scheduled VM; reloads on config change; records + alerts on scheduled runs
  that can't even start.
- `jobs/notifications.py` — provider-based failure alerts (Jira Service Management
  first), driven by config; no-op when disabled.

`repository/` — the backups on disk:

- `repository/catalog.py` — filesystem-derived backup catalog: enumerate chains, per-chain
  detail (`virtnbdrestore -o dump`), delete a chain, retention, orphan handling.
- `repository/storage.py` — volume free/total (`shutil.disk_usage`) and per-UUID used bytes.
- `repository/mount.py` — read-only file-restore mounts: maps a chain to `/dev/nbdN`,
  mounts its filesystems, reaps idle mounts.

The separate programs:

- `cli/` — the standalone client + local PKI tooling (`nbctl`):
  `cli/client.py` (the API client CLI + `pki init`), `cli/ca.py`
  (in-process CA/leaf primitives), `cli/pki.py` (idempotent bootstrap of the
  CA + server cert + the three client certs, plus gateway staging). This is
  the **only** place that generates certificates.
- `gateway/` — the Starlette gateway: serves the static web UI and
  reverse-proxies to backup servers over mTLS behind its own auth. See
  [SPEC §5 “Web UI authentication”](SPEC.md).

---

## 5. Transport & mTLS design

The transport is a **single HTTPS listener with mandatory mTLS** — no plain HTTP,
no Unix socket — plus an **admin role**. Two simpler alternatives are deliberately
not used:

- *Optional TLS over plain HTTP* carries no client identity and leaves an
  unauthenticated plaintext surface.
- *A two-transport model* — a certless local Unix socket for admin plus an
  HTTPS+mTLS network listener — can't carry identity on the socket side. "Local"
  is instead the admin certificate from a loopback peer address, so one transport
  keeps a whole class of "which listener am I on" ambiguity out of the
  authorization logic.

The PKI is **CLI-owned, not self-bootstrapping**: the server generates nothing.
`nbctl pki init` creates the CA + server cert + the three client certs
(`admin`, `ui`, `metrics`) into the default locations (idempotent, never
overwriting) and stages the UI's client bundle; the server refuses to start if
the material is absent. The three client CNs are fixed constants — there is no
server-side issuance endpoint and no arbitrary client-cert minting. This keeps
the CA key off the server's request path entirely — the server holds only what
it needs to *verify* peers.

Consequences that are easy to trip over (kept here because they're the *reasons*
behind non-obvious code):

- uvicorn doesn't expose the peer cert in the ASGI scope, so `ClientCertProtocol`
  (an H11 subclass) injects the verified cert — both the parsed dict and the raw
  **DER** — via a `scope` **property setter**, a minimal seam that avoids
  reimplementing uvicorn's request loop. The DER is what lets the backend recover
  the peer's public key to verify a user assertion (the parsed dict has CN/SANs
  but no key material).
- CA/leaf certs must carry SubjectKeyIdentifier + AuthorityKeyIdentifier —
  Python's `ssl` rejects a chain without them even though `curl` is lenient.
- The httpx client must build a single `ssl.SSLContext` (it can't mix
  `verify=<cafile>` with `cert=`).

**User assertions instead of a shared secret.** The web UI conveys each browser
user's role to the backend as a JWS in `x-ncb-user-assertion`, signed with the
gateway's `gateway` Ed25519 key and verified against *this connection's* peer
cert (channel binding). This reuses the PKI already in place — no shared HMAC
secret to distribute — and is spoof-proof: forging an assertion needs the
`gateway` private key, which is exactly what authenticates the gateway's mTLS
channel. The backend honors it only over the `gateway` peer, and a `gateway`
peer presenting no valid assertion is rejected (403 — no read-only fallback); the
gateway always strips any browser-supplied header and re-mints. A stolen token
is useless off that channel, so no revocation machinery is needed for its 120 s
life. Keeping the same key for both TLS identity and assertion signing means one
`gateway` key across `gateway.servers`; per-server `gateway` keys are the documented
hardening if per-server assertion `aud` isolation is ever wanted.

The resulting permissions/roles and the CLI PKI commands are specified in
[SPEC §5](SPEC.md).

**Known cost.** `ClientCertProtocol` is the one place coupled to a uvicorn
internal (the private `H11Protocol` + its per-request `scope` assignment); there
is no portable ASGI mechanism for peer certificates (the ASGI TLS-extension PR has
sat unmerged in uvicorn since 2021), and even Hypercorn — which implements the
standard extension — would be server-specific, so switching servers wouldn't
remove the coupling, only relocate it. We therefore keep the adapter confined to
`auth/security.py` (app code depends only on its scope-key contract, never on uvicorn),
guard it with the real-TLS `tests/test_mtls.py` and a fast unit test of the
adapter, and pin an upper uvicorn bound so a version that could change those
internals is a deliberate, test-gated upgrade rather than a silent break.

---

## 6. Durability invariant (DB loss is survivable)

A deliberate architectural invariant: **the SQLite DB is never the source of
truth for what backups exist.** It holds operational job history and a copy of
the config that the config file can rebuild. The DB lives under
the state dir (`NC_BACKUP_STATE_DIR`, off the backup volumes); catalog, restore,
delete, and
storage are all filesystem-derived (reading `{repository.dir}/{uuid}/…` across
every configured repository, plus `virtnbdrestore -o dump` and the YAML config),
so deleting or corrupting `jobs.db` costs only run history and live replay of
past jobs — you can still browse, restore, and delete backups. Backups for a
UUID missing from config still list, as **orphans**. See [SPEC §14](SPEC.md) for
the full guarantees.

---

## 7. Out of scope (future)

- **Central multi-server aggregation.** The gateway federates many servers for
  *access* (§2), but a cross-server rollup — one merged view or metrics total
  across backup servers — does not exist; you switch between servers.
- **Live cross-cluster migration handling** beyond UUID-keyed storage.
- **Automatic expiry of orphaned backups.** Orphans are pruned manually today; a
  global "orphans older than N" sweep is a possible addition.
