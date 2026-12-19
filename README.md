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

nc-backup runs in Docker (`compose.yaml`) and is managed with `make` (`make
help` lists the targets), with the layout the other ncubed servers use: the repo
in `/opt/ncubed/servers/nc-backup/app`, make's settings in `../env/.env`, and
configs, PKI, state and backups in `../volumes`.

```bash
mkdir -p /opt/ncubed/servers/nc-backup/app
cd /opt/ncubed/servers/nc-backup/app
git clone git@github.com:NetNeutralNetworks/backup.git .
sudo make install            # or: sudo make install ROLE=all FQDN=backup1.example.com
```

`ROLE` picks the services: `api` (the backup server), `gateway` (the web UI,
for remote backup servers) or `all`. It is asked once and saved in `../env/.env`.
`make install` then installs Docker (if missing), loads the `nbd` module for
file-restore mounts (now and at boot), creates the bind-mount folders, writes
minimal service configs (`../volumes/api/config.yaml`,
`../volumes/gateway/config.yaml`; existing ones are kept) and starts the stack:
the API on `:8443`, the web UI on `:9443`. The web UI's `admin` password is
printed once; for OIDC logins set `auth.mode: oauth` in the gateway config (see
`gateway.config.example.yaml`). With `ROLE=all` the local API is enrolled in the
gateway as server `local` while the gateway has no servers yet.

The API generates the SSH key it logs in to the hypervisors with on first start
(`../volumes/api/qemu-ssh/id_ed25519`); to use your own, put it there before.
Add its public key to root's `authorized_keys` on every hypervisor: **SSH key**
on the server's page in the web UI (Backup servers → Open), or `docker exec
nc-backup-api nbctl ssh-key show`. Then add clusters in the web UI or with
`nbctl` in the API container (`docker exec -it nc-backup-api nbctl clusters add
…`). Host keys are managed by the service — see **SSH host keys** below.

Site specifics (Traefik labels, host networking, other ports) go in an untracked
`compose.override.yaml`: make runs plain `docker compose`, which merges it.

**Updates.** `sudo make deploy` backs up, then runs `make update`: `git pull
--ff-only`, build, and restart. It refuses while the API has active jobs
(backups, restores, file-restore mounts), as a restart kills them; `FORCE=1`
restarts anyway. `sudo make backup` writes configs, PKI and databases to
`../volumes/backups/` (the archive holds private keys); to roll back, check out
the previous tag and `sudo make restore FILE=<archive> CONFIRM=yes`.

**Remote backup servers.** On the backup server (`ROLE=api`), `docker exec
nc-backup-api nbctl pki export-gateway --stdout` prints its enrollment string.
Add it in the web UI, or on the gateway host with `docker exec -i
nc-backup-gateway nbctl gateway servers add -` (paste the string, then Ctrl-D),
then `sudo make restart`.

### Without Docker

1. Install the tools on the backup server:

   ```bash
   apt install libvirt-clients          # virsh — discovery + recovery
   # virtnbdbackup >= 2.54 (maps compressed backups; --json log output, passed to every run; and
   # --ssh-private-key, used on the qemu+ssh data
   # path). The Ubuntu archive lags — install the project's pinned .deb:
   V=2.55; curl -fsSLO "https://github.com/abbbi/virtnbdbackup/releases/download/v${V}/virtnbdbackup_${V}-1_all.deb"
   apt install "./virtnbdbackup_${V}-1_all.deb"
   pip install .                        # nc-backup + API + client + web UI
   ```

2. Make sure each hypervisor is reachable by FQDN and the backup server's SSH
   key can log in as root (the libvirt URI defaults to
   `qemu+ssh://root@{fqdn}/system`). Host keys are managed by the service —
   see **SSH host keys** below.

3. Copy the example configs into place — one per service:

   ```bash
   cp api.config.example.yaml     /etc/ncubed/nc-backup/api/config.yaml
   cp gateway.config.example.yaml /etc/ncubed/nc-backup/gateway/config.yaml
   ```

   Fill in at least one `backup_server.repositories.repositories` entry and one
   cluster in the API file. In the gateway file, set a password for each
   `auth.local.users` entry or remove the entry: the gateway refuses to start
   with an empty or example password.

4. Run the services:

   ```bash
   nc-backup serve-api --config-file /etc/ncubed/nc-backup/api/config.yaml
   # optional gateway (web UI + API proxy; separate process, its own config file):
   nc-backup serve-gateway --config-file /etc/ncubed/nc-backup/gateway/config.yaml
   ```

## Transport: HTTPS with mandatory mTLS

The API is served **only** over HTTPS with mutual TLS — no plain HTTP.

- **Generate the certificates with the client** (the server never generates
  certs). Two independent commands, two independent trust anchors:

  ```bash
  nbctl tls init      # the server cert both listeners present, + its CA
  nbctl pki init      # the client CA + the three fixed client certs
  ```

  `tls init` mints the server certificate (`tls/server.pem`/`server.key`) and
  the CA that signed it (`tls/cacert.pem`) — the anchor clients and browsers
  verify the server against. `pki init` mints the client CA plus **exactly
  three client certs** with fixed common names — **admin** (`nc-backup-admin`),
  **gateway** (`nc-backup-gateway`), and **metrics** (`nc-backup-metrics`, the
  Prometheus scrape identity) — under `api/pki/`; the API listener verifies
  clients against that CA and nothing else. It also stages the `gateway` bundle
  for the gateway. All locations are **fixed** under `/etc/ncubed/nc-backup`
  (`NC_BACKUP_ROOT` moves the whole tree). Neither CA *key* is ever written.
  Keep the admin bundle (`api/pki/admin.pem` + `.key` + `api/pki/cacert.pem`)
  safe (keys are `0600`). Both commands are idempotent and never overwrite; in
  Docker, set `NC_BACKUP_INIT_CERTS=1` to run them from the entrypoint on first
  boot. The server **refuses to start** if the material is absent. To supply
  your own certs, place the files at those fixed paths instead. Because the
  anchors are separate, `nbctl tls init --force` replaces the server cert
  without touching the client PKI (enrolled gateways then re-enroll — they pin
  the old server CA).
- **The API accepts only those three certs**, matched by fixed common name; a
  connection without a CA-signed cert is rejected at the TLS handshake, and a
  recognised cert's role is fixed by its identity (admin → superuser, metrics →
  the `metrics` role, gateway → a per-user role carried in a signed assertion). There
  is no configurable client allow-list.
- **The local CLI just works** on the server host: `nbctl status`
  auto-loads the admin bundle from the default PKI dir and connects to
  `https://localhost:8443`.
- **Remote clients** connect with
  `nbctl --url https://host:8443 --cert client.pem --key client.key --cacert cacert.pem`.

### Remote deployment (gateway and API on separate hosts)

The gateway verifies the API's certificate **fully** — CA chain *and* hostname —
with no opt-out. A gateway reaching the API over a name or address other than
the API host's own hostname needs that name provisioned deliberately, or the
mTLS connection fails. Three requirements:

1. **Add the gateway-facing address to the API's cert SANs before generating
   the server cert.** By default `tls init` only covers the API host's
   `hostname` plus loopback (`localhost`/`127.0.0.1`/`::1`). List the exact
   host or IP the gateway's `servers[].url` uses under `tls.server_names` in
   the API config, then run `nbctl tls init`. This SAN is required twice over:
   the gateway's TLS hostname check *and* the per-request assertion binding
   (the API rejects a `server` claim that isn't one of its own cert names).
2. **Enroll the API host on the gateway.** `nbctl pki export-gateway` on the
   API host packages its URL, server CA cert and gateway client bundle as one
   string; `nbctl gateway servers add <token>` on the gateway host validates
   it, writes the bundle to `<root>/gateway/mtls/<id>/` (keys `0600`) and
   appends the `servers[]` entry. Bundle paths are derived from the id — there
   is nothing to configure.
3. **Point `servers[].url` at that exact SAN.** Use the hostname/IP added in
   step 1 — a bare IP works only if it is itself a SAN.

Each direction has its own anchor: the gateway verifies the API's server cert
against the bundled server CA, and the API authenticates the gateway's
`gateway` client cert against its client CA.

## SSH host keys

Hypervisors are reached over `qemu+ssh://`. The trust store you manage here is
`<root>/api/qemu-ssh/known_hosts`. Which connections check it:

- **Commands nc-backup runs on the hypervisor** (`rbd`, `qemu-img`, reading VM
  state files) use `ssh` with this file and `StrictHostKeyChecking=yes`.
- **virsh** (discovery, backups, restores, recovery): libvirt's `qemu+ssh`
  transport runs the `ssh` client, which ignores the URI's `known_hosts=` and
  reads the service user's `~/.ssh/known_hosts` and `/etc/ssh/ssh_known_hosts`.
  **virtnbdbackup**'s own SSH session reads `~/.ssh/known_hosts` as well.
- The Docker image links `~/.ssh/known_hosts` to the trust store at start, so
  there every connection checks it. It leaves a real file in that place alone;
  then virsh and virtnbdbackup trust that file instead. Outside the image, link
  it yourself.

The service has no terminal, so a host key that is not trusted fails the
connection. A `no_verify` in the `uri` is stripped. Trust is
**review-then-confirm**, never automatic:

```bash
nbctl hostkeys scan [--cluster C [--hypervisor H]]  # collect keys (trusts nothing)
nbctl hostkeys pending      # fingerprints awaiting review
nbctl hostkeys confirm SHA256:...   # trust, after out-of-band verification
nbctl hostkeys reject --host hv1.example.com       # or drop them
nbctl hostkeys list         # what known_hosts currently trusts
```

- Adding a hypervisor (API/UI) scans it automatically; so does a cluster's
  **Scan host keys** button on the web UI's clusters page. The response and
  that page show the pending fingerprints until an admin confirms.
  Connections to that host fail until then; a Ceph RBD backup is refused up
  front, naming the host.
- `confirm`/`reject` require the **`hostkey.trust`** permission (the admin role,
  or the admin certificate) — a trust decision, unlike the open `scan`.

**Client key for authentication.** The private key in `<root>/api/qemu-ssh`
(`id_ed25519`, else `id_ecdsa`/`id_rsa`) authenticates every ssh connection.
libvirt/virsh pick it up from the URI's `keyfile=`, but `virtnbdbackup`'s own
ssh session (the data copy) ignores that and must be told explicitly — so
nc-backup passes it as `--ssh-private-key` on backups and restores (needs
virtnbdbackup >= 2.47), auto-resolved from that dir.
- A key that *differs* from the trusted one is flagged `changed` (possible
  MITM) and shows the old fingerprint; confirming it replaces the stale key.
- To seed the trust store, copy an existing known_hosts into
  `<root>/api/qemu-ssh/` or scan + confirm each host once.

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

nbctl backup <uuid> [--level full|inc|diff|copy|auto]   # manual run
nbctl backup <uuid> <uuid> …      # one queued backup per VM
nbctl jobs                        # history (newest first)
nbctl stream <job-id>             # live output (SSE)
nbctl cancel <job-id>

nbctl repositories                # configured backup repositories
nbctl backups list <uuid>         # browse chains (across repositories)
nbctl backups get <uuid> <rotation> <chain> [--repository <name>]
nbctl restore <uuid> --list pools    # eligible libvirt storage pools on the target
nbctl restore <uuid> --pool <pool>   # restore into <pool>/<uuid> [--repository <src>]
nbctl restore <uuid>                 # Ceph RBD backup: new images in the original pool
nbctl restore <uuid> --list rbd-pools     # libvirt rbd pools a Ceph RBD backup can restore into
nbctl restore <uuid> --list bridges       # bridges and libvirt networks on the target
nbctl restore <uuid> --name web-copy --disk-pool vdb=fast \
      --nic 1=bridge:br0,keep-mac --nic 2=network:lab   # a NIC not named is left out
nbctl restore <uuid> --mode new_vm --project <id> --nic 1=network:<id>,ip=10.0.0.5
nbctl restore <uuid> --target-cluster <zone> --mode new_vm --pool <pool> \
      --domain <id> --account <name> --offering <id> --template <id> \
      --nic 1=network:<id>           # a KVM cluster's VM as a new CloudStack VM
nbctl restore <uuid> --target-cluster <kvm> --pool <pool> --nic 1=bridge:br0   # a zone's VM on KVM
nbctl restore <uuid> … --check       # the server's check; nothing starts
nbctl restore <uuid> <uuid> …        # one queued restore per VM, the same options for each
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
  `nbctl tls`/`nbctl pki`; the API writes config changes back to it atomically.
- [gateway.config.example.yaml](gateway.config.example.yaml) — `tls` +
  `gateway` (the gateway: web UI + API proxy). Read by `serve-gateway`.

Comments in each example describe every field.

**Every path the service owns is fixed** — the config files carry no path
settings. The tree hangs off `NC_BACKUP_ROOT` (default `/etc/ncubed/nc-backup`):

```
<root>/api/config.yaml     API service config
<root>/api/pki/            client CA cert + admin/gateway/metrics client bundles
<root>/api/qemu-ssh/       libvirt ssh identity + known_hosts
<root>/api/qemu-tls/       libvirt client certs (?pkipath=)
<root>/tls/                server.pem, server.key + the server CA (cacert.pem)
<root>/gateway/config.yaml gateway service config
<root>/gateway/mtls/       gateway client bundle; <id>/ per enrolled server
```

Operational state (job history, gateway sessions, fleet cache) lives under
`NC_BACKUP_STATE_DIR` (default `/var/lib/nc-backup`). A config that still
carries a path key (`tls.cert`, `system.pki`, `gateway.state_dir`,
`servers[].cert`, …) is refused at startup with an error naming the key and its
fixed location — delete the key; to relocate, set `NC_BACKUP_ROOT` instead.
Deployment choices (`repositories[].dir`, `mount_dir`, `scratch_dir`) remain
configurable.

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

## Gateway (web UI)

`nc-backup serve-gateway` serves the web UI (clusters/VMs, jobs with live log
streams, storage, orphans, retention cleanup, config editor) and reverse-
proxies to one or more backup servers over mTLS — the browser never holds a
client certificate. See [src/nc_backup/gateway/README.md](src/nc_backup/gateway/README.md).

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

### Restoring a Ceph RBD backup

A restore writes every disk to a new image `<image>-restored-<timestamp>` in
its original pool (`--pool` picks a libvirt rbd pool) and defines the VM on those images
as `<name>-restored-<timestamp>`. Existing images are never written. The target
hypervisor needs an active libvirt rbd pool for the Ceph pool the images go
into; a restore to a host without one is refused.

Without nc-backup: an RBD chain holds one `rbd export-diff` file per disk and
restore point. Apply them in order to a new image, on a host with `rbd` and
access to the pool:

```bash
cd ${BACKUP_DIR}/${VM_UUID}/${ROTATION}/${CHAIN}
cat chain.meta.json                               # disk → pool/image it came from
sha256sum -c *.sha256                             # files are intact (plain files)

cat vda.ncbackup.0.rbd.json                       # object size, features, data pool
rbd create --size 1 ${POOL}/${NEW_IMAGE}          # import-diff resizes it; add
                                                  # --object-size, --image-feature … to match
rbd import-diff vda.full.data ${POOL}/${NEW_IMAGE}
rbd import-diff vda.inc.ncbackup.1.data ${POOL}/${NEW_IMAGE}   # … up to the point wanted
rbd snap purge ${POOL}/${NEW_IMAGE}               # drop the imported ncbackup-* snapshots
```

A backup taken with `compress` is a zstd file under the same name (`file`
tells which a file is; a chain can hold both). Unpack it on the way; the
`.sha256` is that of the unpacked stream:

```bash
zstd -dc vda.full.data | sha256sum                # equals vda.full.data.sha256
zstd -dc vda.full.data | rbd import-diff - ${POOL}/${NEW_IMAGE}
```

Repeat per disk, then define the VM from `vmconfig.ncbackup.<N>.xml` with its
disks pointed at the new images.

To pick out files instead, map a disk's files to a block device (needs
`nbdkit` with its Python plugin, `qemu-nbd` and the `nbd` module):

```bash
python src/nc_backup/ceph/rbdmap.py -f vda.full.data,vda.inc.ncbackup.1.data -d /dev/nbd0 -p 10900
```

## Development

```bash
python -m venv .venv && .venv/bin/pip install -e .[dev]
.venv/bin/python -m pytest
```

Tests stub `virtnbdbackup`/`virtnbdrestore` and libvirt discovery — no
hypervisor is needed. `ARCHITECTURE.md` documents the design decisions and rationale.
