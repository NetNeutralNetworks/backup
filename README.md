# NC-Backup

Backup service for KVM/QEMU virtual machines, built around
[virtnbdbackup](https://github.com/abbbi/virtnbdbackup). A long-lived service
owns the schedule and exposes a control-plane **HTTPS API with mandatory
mTLS**, a **CLI client**, and an optional **web UI**. YAML is the source of
truth for configuration.

- VMs belong to a **cluster** (a set of hypervisors), not to a single host,
  and are identified by their **libvirt domain UUID** — backup history and
  checkpoints survive a VM moving between hypervisors.
- Backups are written to a **repository** (a named directory); multiple
  repositories are supported, one is the default, each has a max-concurrent-backups
  cap, and each VM writes to its assigned repository (else the default). A VM's
  backups may span repositories over time; browse/restore/retention aggregate
  across them.
- Within a repository, backups are self-contained **chains** (a full + its
  incrementals) under `{repository.dir}/{uuid}/{rotation}/{chain}/`, browsable,
  restorable and deletable per chain — directly from the filesystem, no database
  required.
- Retention (count- or age-based) runs automatically after each successful
  backup and never deletes the newest restorable chain.
- Failed/cancelled runs are cleaned up on the hypervisor (leftover state-change
  lock, checkpoints, scratch) so the next backup starts clean; failure alerts
  go to the configured notifications provider (Jira Service Management).

## Installation

1. Install the tools on the backup server:

   ```bash
   apt install libvirt-clients          # virsh — discovery + recovery
   # virtnbdbackup >= 2.47 (for --ssh-private-key, used on the qemu+ssh data
   # path). The Ubuntu archive lags — install the project's pinned .deb:
   V=2.47; curl -fsSLO "https://github.com/abbbi/virtnbdbackup/releases/download/v${V}/virtnbdbackup_${V}-1_all.deb"
   apt install "./virtnbdbackup_${V}-1_all.deb"
   pip install .                        # nc-backup + API + client + web UI
   ```

2. Make sure each hypervisor is reachable by FQDN and the backup server's SSH
   key can log in as root (the libvirt URI defaults to
   `qemu+ssh://root@{fqdn}/system`). Host keys are managed by the service —
   see **SSH host keys** below.

3. Copy the example configs into place — one per service:

   ```bash
   cp api.config.example.yaml        /etc/ncubed/nc-backup/api/config.yaml
   cp management.config.example.yaml /etc/ncubed/nc-backup/management/config.yaml
   ```

   Fill in at least one `backup_server.repositories.repositories` entry and one
   cluster in the API file.

4. Run the service — directly, or via the systemd units in `deploy/`:

   ```bash
   nc-backup serve-api --config-file /etc/ncubed/nc-backup/api/config.yaml
   # optional web UI (separate process, its own config file):
   nc-backup serve-ui  --config-file /etc/ncubed/nc-backup/management/config.yaml
   ```

   ```bash
   cp deploy/nc-backup.service deploy/nc-backup-ui.service /etc/systemd/system/
   systemctl enable --now nc-backup.service
   ```

## Transport: HTTPS with mandatory mTLS

The API is served **only** over HTTPS with mutual TLS — no plain HTTP.

- **Generate the PKI with the client** (the server never generates certs):

  ```bash
  nbctl pki init      # idempotent — never overwrites existing certs
  ```

  It creates a CA, a server certificate, and **exactly three client certs** with
  fixed common names — **admin** (`nc-backup-admin`), **ui** (`nc-backup-ui`, for
  the web UI), and **metrics** (`nc-backup-metrics`, the Prometheus scrape
  identity) — and stages the `ui` bundle for the web UI. The CA (`cacert.pem` +
  `cacert.key`) and the three client bundles go under `system.pki` (default
  `/etc/ncubed/nc-backup/api/pki`); the server cert (`server.pem`/`server.key`) plus
  a copy of `cacert.pem` go under `/etc/ncubed/nc-backup/tls`. Keep the admin bundle
  (`api/pki/admin.pem` + `.key` + `api/pki/cacert.pem`) safe (keys are `0600`). In
  Docker, set `NC_BACKUP_INIT_CERTS=1` to run this from the entrypoint on first
  boot. The server **refuses to start** if the material is absent. To supply your
  own PKI, drop the files in place instead of running `pki init`.
- **The API accepts only those three certs**, matched by fixed common name; a
  connection without a CA-signed cert is rejected at the TLS handshake, and a
  recognised cert's role is fixed by its identity (admin → superuser, metrics →
  the `metrics` role, ui → a per-user role carried in a signed assertion). There
  is no configurable client allow-list.
- **The local CLI just works** on the server host: `nbctl status`
  auto-loads the admin bundle from the default PKI dir and connects to
  `https://localhost:8443`.
- **Remote clients** connect with
  `nbctl --url https://host:8443 --cert client.pem --key client.key --cacert cacert.pem`.

### Remote deployment (UI and API on separate hosts)

The web UI verifies the API's certificate **fully** — CA chain *and* hostname —
with no opt-out. A UI reaching the API over a name or address other than the API
host's own hostname needs that name provisioned deliberately, or the mTLS
connection fails. Three requirements:

1. **Add the UI-facing address to the API's cert SANs before generating the
   PKI.** By default `pki init` only covers the API host's `hostname` plus
   loopback (`localhost`/`127.0.0.1`/`::1`). List the exact host or IP the UI's
   `servers[].url` uses under `tls.server_names` in the API config, then run
   `nbctl pki init`. This SAN is required twice over: the UI's TLS hostname check
   *and* the per-request assertion binding (the API rejects a `server` claim that
   isn't one of its own cert names).
2. **Share one CA and copy the ui bundle to the UI host.** `pki init` mints a
   single CA that signs both the server cert and the client certs — there is no
   support for two independent CAs. Copy `ui-user.pem`, `ui-user.key` and
   `cacert.pem` from the API host's PKI dir (`system.pki`, default
   `/etc/ncubed/nc-backup/api/pki`) to where the UI's `servers[].cert`/`key`/`cacert`
   point (default `/etc/ncubed/nc-backup/management/mtls`; keys stay `0600`).
3. **Point `servers[].url` at that exact SAN.** Use the hostname/IP added in
   step 1 — a bare IP works only if it is itself a SAN.

The API in turn authenticates the UI by its `ui-user` client cert, which the
shared CA (step 2) signed — so the same CA anchors both directions.

## SSH host keys

Hypervisors are reached over `qemu+ssh://`, and every connection (discovery,
backups, restores, recovery) verifies the host against
`{system.qemu_ssh}/known_hosts` — the service appends libvirt's
`known_hosts=`/`keyfile=` ssh parameters to the URI, so the trust store is
exactly the one you manage here (an explicit `known_hosts=` param wins, but a
`no_verify` in the `uri` is stripped — verification is always pinned). Trust is
**review-then-confirm**, never automatic:

```bash
nbctl hostkeys scan [--cluster C [--hypervisor H]]  # collect keys (trusts nothing)
nbctl hostkeys pending      # fingerprints awaiting review
nbctl hostkeys confirm SHA256:...   # trust, after out-of-band verification
nbctl hostkeys reject --host hv1.example.com       # or drop them
nbctl hostkeys list         # what known_hosts currently trusts
```

- Adding a hypervisor (API/UI) scans it automatically; the response and the
  web UI's clusters page show the pending fingerprints until an admin
  confirms. Connections to that host fail until then.
- `confirm`/`reject` require the **`hostkey.trust`** permission (the admin role,
  or the admin certificate) — a trust decision, unlike the open `scan`.

**Client key for authentication.** The private key in `{system.qemu_ssh}`
(`id_ed25519`, else `id_ecdsa`/`id_rsa`) authenticates every ssh connection.
libvirt/virsh pick it up from the URI's `keyfile=`, but `virtnbdbackup`'s own
ssh session (the data copy) ignores that and must be told explicitly — so
nc-backup passes it as `--ssh-private-key` on backups and restores (needs
virtnbdbackup >= 2.47), auto-resolved from `system.qemu_ssh`.
- A key that *differs* from the trusted one is flagged `changed` (possible
  MITM) and shows the old fingerprint; confirming it replaces the stale key.
- Existing deployments: with the default `qemu_ssh` (`/etc/ncubed/nc-backup/api/qemu-ssh`)
  nothing changes — already-trusted hosts stay trusted. If you point `qemu_ssh`
  elsewhere, seed it by copying your known_hosts or scan + confirm each host
  once.

## Everyday use (CLI)

Every API endpoint has a matching `nbctl` command. `-v` prints the
underlying API call, `--raw` the raw response body.

```bash
nbctl status                      # service + scheduler summary
nbctl config get [section]        # read config (secrets redacted)
nbctl clusters add --json '{"name": "cluster-a"}'
nbctl hypervisors add cluster-a --json '{"name": "hv1", "fqdn": "hv1.example.com"}'
nbctl domains cluster-a           # discover libvirt domains to add
nbctl vms add cluster-a --json '{"uuid": "...", "schedule": "0 1 * * *"}'

nbctl backup <uuid> [--level full|inc|copy|auto]   # manual run
nbctl jobs                        # history (newest first)
nbctl stream <job-id>             # live output (SSE)
nbctl cancel <job-id>

nbctl repositories                # configured backup repositories
nbctl backups list <uuid>         # browse chains (across repositories)
nbctl backups get <uuid> <rotation> <chain> [--repository <name>]
nbctl restore <uuid> --list-pools    # eligible libvirt storage pools on the target
nbctl restore <uuid> --pool <pool>   # restore into <pool>/<uuid> [--repository <src>]
nbctl storage                     # per-repository volume + per-VM usage
nbctl cleanup [--delete]          # retention dry-run / apply
nbctl orphans list                # backups whose VM left the config
```

Scheduling is built in (APScheduler cron triggers per VM with misfire
coalescing) — **no cron entries are needed**. A VM without a `schedule` is
only backed up manually.

## Configuration

Two files, one per service, each with a shared `tls` section:

- [api.config.example.yaml](api.config.example.yaml) — `tls` + `backup_server`
  (a `config` block of system/backup/runner/notifications/api, plus the
  `repositories` and `clusters` data resources). Read by `serve-api` and
  `nbctl pki`; the API writes config changes back to it atomically.
- [management.config.example.yaml](management.config.example.yaml) — `tls` +
  `management` (the web UI). Read by `serve-ui`.

Comments in each example describe every field.

To run virtnbdbackup from its container instead of a native install, set a
docker template as the runner (placeholders `{backup_dir}`, `{ssh_dir}`,
`{hostname}`, `{uuid}` are substituted):

```yaml
runner:
  backup_command: >-
    docker run --rm -v /run:/run -v /var/tmp:/var/tmp
    -v {backup_dir}:{backup_dir} -v {ssh_dir}:/etc/ncubed/nc-backup/api/qemu-ssh
    --hostname {hostname} --network host --name nc-backup-{uuid}
    ghcr.io/abbbi/virtnbdbackup virtnbdbackup
  restore_command: >-
    docker run --rm -v /run:/run -v /var/tmp:/var/tmp
    -v {backup_dir}:{backup_dir} -v {ssh_dir}:/etc/ncubed/nc-backup/api/qemu-ssh
    --hostname {hostname} --network host --name nc-backup-{uuid}
    ghcr.io/abbbi/virtnbdbackup virtnbdrestore
```

## Web UI

`nc-backup serve-ui` serves a dashboard (clusters/VMs, jobs with live log
streams, storage, orphans, retention cleanup, config editor) and reverse-
proxies to one or more backup servers over mTLS — the browser never holds a
client certificate. See [nc_backup/management/README.md](nc_backup/management/README.md).

## Manual restore / inspection (without the service)

Backups are plain virtnbdbackup chains on disk, so `virtnbdrestore` works on
them directly — useful for disaster recovery when the service is unavailable:

```bash
# Restore a chain (up to the most recent point; -u <checkpoint> for less recent)
virtnbdrestore -U qemu+ssh://root@${HV_FQDN}/system -cD \
  -i ${BACKUP_DIR}/${VM_UUID}/${ROTATION}/${CHAIN} -o /var/lib/libvirt/images/restore/

# Show what a chain contains
virtnbdrestore -i ${BACKUP_DIR}/${VM_UUID}/${ROTATION}/${CHAIN} -o dump

# Verify a chain
virtnbdrestore -i ${BACKUP_DIR}/${VM_UUID}/${ROTATION}/${CHAIN} -o verify

# Mount a backup as a block device to pick out files
modprobe nbd
virtnbdmap -f ${BACKUP_DIR}/${VM_UUID}/${ROTATION}/${CHAIN}/vda.full.data
```

## Development

```bash
python -m venv .venv && .venv/bin/pip install -e .[dev]
.venv/bin/python -m pytest
```

Tests stub `virtnbdbackup`/`virtnbdrestore` and libvirt discovery — no
hypervisor is needed. `ARCHITECTURE.md` documents the design decisions and rationale.
