# nc-backup management web UI

The web UI is part of the `nc_backup` package (module `nc_backup.management`).
It runs as a **separate process** from the backup API but reads the **same
config file** — the `management:` section.

## How it works

The backup API only speaks HTTPS with **mandatory mTLS**, and a browser can't
present a client certificate — so this is a reverse proxy that:

- serves the static frontend (`static/`), and
- can front **several** backup servers: it holds each server's client cert + CA
  (from `management.servers`) and forwards `/s/{server}/api/*` and
  `/s/{server}/health` to that backend, streaming SSE through. The UI shows a
  read-only **server picker**.
- sits behind **authentication** — a fixed local user (dev) or OIDC/OAuth
  (prod), selected in the config. Certs and secrets stay on the host, never in
  the browser.

Installed with the package (`pip install -e .`) — no separate extra.

## Run

```sh
nc-backup serve-ui --config-file /etc/ncubed/backup/config/config.yaml
```

Started separately from `nc-backup serve-api` (the backup API). With
`management.https: true` the UI serves HTTPS using the **shared `tls`
certificate** — the same cert the backup API presents. Bootstrapping that PKI
is done by the backup service (`nc-backup serve-api`); if the UI is on a host
without it, point `tls.cert/key` at existing certs or set `https: false`.
`--host`/`--port` override the listener.

### Config (the `management:` section)

```yaml
management:
  enabled: true
  host: "::"
  port: 9443
  https: true                         # serve over the shared tls cert
  session_secret: "<random hex>"      # signs the session cookie
    mode: local                       # none | local | oauth
    local: { username: admin, password: "changeme" }   # plaintext or a pbkdf2_sha256$… hash
    # oauth: { issuer, client_id, client_secret, redirect_base, scopes }
  servers:
    # cert/key/cacert default to the ui-user bundle under
    # /etc/ncubed/backup/management/mtls — set them only to override.
    - { id: local, label: "Local", url: "https://localhost:8443", default: true }
```

- **`mode: none`** disables the login entirely (dev; bind to localhost only).
- **`mode: local`** is one fixed user. Store a hash instead of plaintext:
  `pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>`.
- **`mode: oauth`** is OIDC Authorization-Code (register `{redirect_base}/auth/callback`
  at your provider). Behind real TLS, set the session cookie to `https_only`
  (a one-line change in `management/app.py`).
- Each backend needs its own mTLS client cert. Mint one per server with
  `nc-backup client clients create --cn dashboard --authorize` and point the
  server entry's `cert`/`key`/`cacert` at it. The **CLI** reads the same
  `servers` list — `nc-backup client --server <id> …`, defaulting to the entry
  marked `default: true`.

Light/dark theme toggle in the sidebar footer (first visit follows the OS
`prefers-color-scheme`; the choice persists in `localStorage`).

## Pages

- **Dashboard** — service/scheduler status, storage gauge, recent jobs, next
  scheduled runs, live event feed (SSE).
- **Servers** — every managed backend and its live status (version, scheduler,
  backup dir, mTLS listener, allowed clients, reachability); switch the active
  server from here or the sidebar picker.
- **Clusters** — hypervisors + VMs per cluster (labelled with the active backup
  server + each hypervisor's resolved connection URI), with add, edit and remove
  dialogs (clusters, hypervisor fqdn/uri/nbd, VM schedule/rotation/type/disks).
  "Add VMs" discovers the cluster's libvirt domains
  (`GET /clusters/{c}/domains`), lists the unconfigured ones as checkboxes
  (plus manual UUID entry), and adds the checked set in one batch with shared
  properties (`POST /clusters/{c}/vms` accepts a list, all-or-nothing).
- **VMs** — all VMs; per-VM detail with location (virsh discovery), storage
  used, backup chains (expandable detail; delete with an explicit *force*
  option — the server 409s unforced deletes), manual backup (level override),
  restore and edit dialogs. **Remove** deletes the VM from config: its backups
  are always trimmed to the newest chain, kept on disk as an *orphan*.
  An **Orphaned backups** section lists backups of deleted VMs/clusters
  (`GET /orphans`, meta.json-enriched) — still restorable (explicit
  hypervisor pick required) and prunable (typed confirmation deletes
  everything). Cluster deletion (typed confirmation) orphans all its VMs the
  same way. The edit dialog's schedule/rotation fields are a
  live **cron editor**: plain-English description, next fire times (UTC +
  local; rotation shows period boundaries instead), per-field `?` help, and
  warnings for the two server gotchas (dom+dow both set → rejected; numeric
  weekdays → cron/APScheduler disagree on 0=Sun vs 0=Mon).
- **Storage** — separate dashboard: volume gauge, totals, and per-VM usage
  (bytes, chains, restore points) sorted by size.
- **Jobs** — global history with status/kind filters, live-updating; job
  detail with live SSE log stream, executed commands, cancel.
- **Config** — tabbed per-section editor (system/backup/runner/notifications/
  api/scheduler/clusters) generated from the **pydantic models themselves**:
  `app.py` imports `nc_backup.config.AppConfig` and serves its JSON schema
  at `/ui/schema` (no schema endpoint on the backup API, nothing duplicated).
  Fields are typed from the schema — ints get number inputs, bools checkboxes,
  enums selects, nullable objects (retention, tls) get a configured/null
  toggle with nested fields, and the notifications provider is a type picker
  that reveals the chosen provider's fields. Saving PUTs the whole section;
  422s are shown per-field.

## Not yet

Multi-server aggregation (the picker switches between servers; there is no
cross-server rollup view).
