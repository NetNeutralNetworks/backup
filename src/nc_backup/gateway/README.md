# nc-backup gateway

The gateway (module `nc_backup.gateway`) serves the web UI and is part of the
`nc_backup` package. It runs as a **separate process** from the backup API and
reads its **own config file** (`<root>/gateway/config.yaml`, where `<root>` is
`/etc/ncubed/nc-backup`; `NC_BACKUP_ROOT` moves the whole tree) — a shared
`tls` section plus the `gateway:` section.

## How it works

The backup API only speaks HTTPS with **mandatory mTLS**, and a browser can't
present a client certificate — so this is a reverse proxy that:

- serves the static web UI (`static/`), and
- can front **several** backup servers: it holds each server's client cert + CA
  (from `gateway.servers`) and forwards `/s/{server}/api/*` and
  `/s/{server}/health` to that backend, streaming SSE through. The UI shows a
  read-only **server picker**.
- sits behind **authentication** — a fixed local user (dev) or OIDC/OAuth
  (prod), selected in the config. Certs and secrets stay on the host, never in
  the browser.

Installed with the package (`pip install -e .`) — no separate extra.

### Static UI layout

The SPA is native ES modules under `static/js/` — no build step. `index.html`
loads `js/main.js` (routing, theme, auth, boot) as the entry module; each view
lives in its own module (`dashboard.js`, `vms.js`, `jobs.js`, …) over shared
plumbing (`core.js` helpers/API, `charts.js` ECharts infra, `components.js`
dialogs/cron editor, `live.js` SSE). Shared mutable state lives in `state.js`:
imported bindings are read-only, so cross-module writes go through its
setters. The gateway serves `index.html` with its files under
`/static/<stamp>/` and a `modulepreload` link per module. The stamp is taken
from the files' names, sizes and change times on every load of the page, and a
file under it is `immutable`: a browser fetches each once per change. The page
itself is `Cache-Control: no-cache` and revalidates by ETag.
The vendored ECharts stays a classic script; modules use the `echarts` global.

## Run

```sh
nc-backup serve-gateway --config-file /etc/ncubed/nc-backup/gateway/config.yaml
```

Started separately from `nc-backup serve-api` (the backup API). `--host`/`--port`
override the listener.

### The gateway's certificate

The gateway serves HTTPS from the fixed `<root>/tls/server.pem`/`server.key`
and refuses to start unless those **and** `<root>/tls/cacert.pem` (the CA that
signed the cert — what browsers import to trust it) are present and loadable.
The :9443 listener is server-cert only and never verifies clients. Generate the
material with:

```sh
nbctl tls init --name gw.example.com
```

This mints a throwaway CA, issues the server cert from it, and writes all three
files to the fixed tls paths. Names come from `--name` (repeatable) plus the
union of both config files' `tls.server_names`; the first becomes the CN, and
loopback is always covered. Trust the written `cacert.pem` in the browser or OS
store to avoid a warning. Co-located with a backup API, the same cert is the
one the API presents — one `tls init` covers both listeners, and the API's
client PKI (`nbctl pki init`, under `<root>/api/pki`) is anchored separately,
so neither command can break the other.

The CA key is discarded immediately, as `pki init` does — so there is no
renewal. Re-running is an idempotent no-op; `--force` reissues, which mints a
*new* CA that must be trusted again (and, co-located, re-enrolling on gateways
that pinned it); that is also how you add a hostname or replace an expiring
cert.

The certificate lasts 10 years, matching its CA (`ca._leaf_not_after` clamps
any leaf to the CA's expiry). Renewal isn't possible — the CA key is discarded —
so a shorter default would only mean an earlier forced replacement.

The exception is a gateway **browsers reach directly**, with no TLS-terminating
proxy in front: Safari and Chrome enforce the CA/Browser-Forum 398-day cap even
on a root you imported yourself, and reject a longer cert outright. Issue that
one with `nbctl tls init --days 397` and plan to replace it yearly (`--force`,
which mints a new CA to trust again).

To use a certificate from a real CA instead, place your own files at the fixed
tls paths and don't run this command — put the issuing chain in `cacert.pem` so
the startup check passes. Fronting the gateway with a TLS-terminating proxy works
too, and is the common production choice.

### Config (the `gateway:` section)

```yaml
tls:                                  # shared server cert (same as the API presents)
  server_names: []
gateway:
  host: "::"
  port: 9443                          # always HTTPS over the shared tls cert
  session_secret: "<random hex>"      # signs the session cookie (≥ 32 chars)
  auth:
    mode: local                       # none | local | oauth (default: local)
    dev_role: admin                   # role granted in mode=none (localhost dev only)
    local:
      users:                          # each user gets a backend role
        - { username: admin, password: "<set one>", role: admin }   # plaintext or a pbkdf2_sha256$… hash
    # oauth: { issuer, client_id, client_secret, redirect_base, scopes, groups_claim, group_roles, default_role }
  servers:
    # written by enrollment; each server's client bundle is derived from its
    # id: <root>/gateway/mtls/<id>/{client.pem,client.key,cacert.pem}
    - { id: local, label: "Local", url: "https://localhost:8443" }
```

- **`mode: none`** disables the login entirely (dev); every request is granted
  `auth.dev_role`. The gateway serves it only to loopback clients — requests from
  any non-loopback peer get 401 regardless of bind address.
- **`mode: local`** (the default) is a users list, each with a backend role
  (`viewer | operator | admin`, or a custom role from the API file's
  `backup_server.config.api.rbac`). With no users configured every login is
  rejected (fail closed). Store a hash instead of plaintext:
  `pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>`.
- **`mode: oauth`** is OIDC Authorization-Code (register `{redirect_base}/auth/callback`
  at your provider); `group_roles` maps the user's groups to a backend role.
  Keep at least one `local.users` entry as a **break-glass** account: the login
  page offers it for when the IdP is unreachable (e.g. DNS is down). Signed-in
  SSO sessions survive an IdP outage until their access token expires. The
  provider must return an ID token on every refresh (Keycloak, Entra ID, Okta
  and Authentik do with the `openid` scope); otherwise users sign in again
  whenever their access token expires.
- Backup servers — co-located or remote — are enrolled (below); enrollment
  writes each server's bundle to its derived `<root>/gateway/mtls/<id>/`
  directory. There are no bundle paths to configure.

## Adding a backup server

Each backup server runs its own CAs, so the gateway needs that server's server
CA cert (to verify its listener) and a client bundle from its client CA.
`pki export-gateway` packages them with the URL into one string, and
`gateway servers add` installs it.

On the **backup server**:

```sh
nbctl pki export-gateway              # → ./<host>-enrollment.txt (0600)
```

The URL defaults to `https://<tls.server_names[0]>:<api.port>`, falling back to
the server certificate's CN; `--url` overrides it. The id and label default to
that hostname. The URL's host must be one of the server certificate's names —
the backend binds each user assertion to the name the gateway verified it as, so
a URL it doesn't recognise would 403 every request. That is checked here rather
than left to fail at runtime.

**The file contains a private key.** Move it over ssh/scp and delete it after.

On the **gateway**:

```sh
nbctl gateway servers add @hv01-enrollment.txt --verify
nbctl gateway servers list -t
nbctl gateway servers rm hv01
```

`add` writes the bundle to `<root>/gateway/mtls/<id>/` (0700, key 0600) and
appends the `servers[]` entry. `--id`/`--label`/`--url` override the exported
values, and `--verify` probes the
backend over the new bundle — a 403 there is the expected answer, since the
gateway identity is only authorized when carrying a per-user assertion, which
only the running gateway mints. **Restart `serve-gateway`** to pick the server
up; clients and signing keys are built at startup.

### …or from the web UI

The **Backup servers** page has the same three actions for signed-in admins:
paste the enrollment string into "Add backup server…", edit a server's name or
URL, and remove one behind a typed confirmation. Editing can also
rotate the credentials — paste a fresh enrollment string — but never exposes the
certificate paths, which stay derived from the server's id.

Until `serve-gateway` restarts, an enrolled server is listed as *restart
required* and a banner sits above every page. That banner is the gateway
comparing its config file against what it actually loaded, so it appears for CLI
and hand edits too, and clears itself on restart.

These routes (`/gateway/servers`) are **admin-only** and refuse a request whose
`Origin` isn't this gateway — the session cookie's `SameSite=lax` is the only
other CSRF defence, and they write a private key and the config file. The same
Origin check covers `/auth/logout`. A tool calling them directly must send the
header; the CLI does not use them at all, it edits the files.

A server already configured is refused: by id, by URL (normalized), and by CA
fingerprint — which catches the same host enrolled again under a different name.
`--force` overrides only the last of these, for two distinct servers that
genuinely share a CA.

`rm` deletes the server's `<root>/gateway/mtls/<id>/` bundle directory along
with the entry.

Light/dark theme toggle in the sidebar footer (first visit follows the OS
`prefers-color-scheme`; the choice persists in `localStorage`).

## Pages

- **Dashboard** — health KPIs (VM protection, storage, days-until-full, backup
  success, scheduled runs; server liveness in all-servers scope, host CPU/memory
  gauges per server), trend charts, live recent activity, next scheduled runs.
  One code path for both scopes, fed by the gateway's `/fleet/*` endpoints
  (`?servers=` scoping in per-server view).
- **Servers** — every backend and its live status (version, scheduler,
  backup dir, mTLS listener, client identities, reachability); switch the active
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
  cluster + hypervisor pick required) and prunable (typed confirmation deletes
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
  that reveals the chosen provider's fields. Secret fields render as password
  inputs with an admin-only reveal (one audited `POST /config/secret` per
  view); a secret left masked is omitted from the save so the stored value
  survives. Saving PUTs the whole section (PATCH when a secret was kept);
  422s are shown per-field. Editing needs `config.admin` — read-only otherwise.
- **Fleet settings** — the Config form applied across servers: the same section
  tabs and the same schema-generated fields, in the same order (both are sorted
  by the served schema), each with a **"set on all" toggle** beside it and its
  current fleet value underneath — `agree — all 4 servers: 900`, or `drift`
  grouped by value (`1095 on 18 (a, b, c, d, +14) · 365 on 2 (c, q)`) so the
  outliers are visible without reading a per-server list. Counts are always
  spelled out, because a server whose read failed contributes to no comparison;
  one warning line names those and the picker carries the reason per server.
  Each tab's header carries a select-all toggle covering that tab's fields,
  shown part-way when only some are on. Only the gateway's fleet-settable
  fields appear — notifications, retention and the tunables in
  `GET /fleet/config`'s `paths`, so the allowlist is served, not restated here.
- **Fleet settings — choosing targets.** A collapsible picker above the tabs,
  laying the servers out in wrapping columns (20 servers is four short rows, not
  a 20-row column; it scrolls past roughly 28):
  filter by id or label, a running `N of M selected` summary, and quick actions
  `all` / `none` / `matching` (what the filter shows) / `differing` (the servers
  whose stored value differs from what the form now holds, over the toggled
  fields — skipping secret-bearing paths, whose fleet values are redacted, and
  never auto-selecting a server that didn't answer). **Nothing is selected
  until you choose**, matching the API's refusal of an implicit "all". The
  selection is held in JS, not read back from the checkboxes, so filtering the
  list or switching tabs can't silently drop a selected server, and the confirm
  modal states the count and every id.
  A field's inputs stay disabled until its toggle is on; applying writes the
  active section to the selected servers in one merge patch per server
  (`POST /fleet/config`), behind that confirm modal — paths and server ids
  only, never values — and reports a tallied per-server
  applied/rejected/unreachable/unknown table with each server's `verified`
  flag. An aborted write leaves the form as typed (nothing was written);
  anything else re-reads the fleet and clears the toggles. Secrets show
  set/not-set (never compared), render as password inputs with no reveal in
  fleet scope, and must be typed in full — omitting one would mean "keep each
  server's own", which is not a fleet-wide value. The nav item appears only for
  callers holding `config.admin` (the gateway enforces regardless).
- **Audit** — the backend audit log (who did which mutating action), tabbed by
  action category (All / Config / Inventory / Catalog / Host keys / Jobs) with actor,
  action, since and limit filters (all server-side); clicking a row opens the
  full entry in a modal. The nav item appears only for callers holding
  `audit.read` (the backend enforces regardless).

