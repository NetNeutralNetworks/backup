# NC-Backup

Backup service for KVM/QEMU virtual machines, built around
[virtnbdbackup](https://github.com/abbbi/virtnbdbackup). A long-lived service
owns the schedule and exposes a control-plane **HTTPS API with mandatory
mTLS**, a **CLI client**, and an optional **web UI**. YAML is the source of
truth for configuration.

- VMs belong to a **cluster** (a set of hypervisors), not to a single host,
  and are identified by their **libvirt domain UUID** — backup history and
  checkpoints survive a VM moving between hypervisors.
- Backups are stored as self-contained **chains** (a full + its incrementals)
  under `{backup.dir}/{uuid}/{rotation}/{chain}/`, browsable, restorable and
  deletable per chain — directly from the filesystem, no database required.
- Retention (count- or age-based) runs automatically after each successful
  backup and never deletes the newest restorable chain.
- Failed/cancelled runs are cleaned up on the hypervisor (leftover state-change
  lock, checkpoints, scratch) so the next backup starts clean; failure alerts
  go to the configured notifications provider (Jira Service Management).

## Installation

1. Install the tools on the backup server:

   ```bash
   apt install libvirt-clients          # virsh — discovery + recovery
   apt install virtnbdbackup            # >= 2.30, or use the docker runner (below)
   pip install .                        # nc-backup + API + client + web UI
   ```

2. Make sure each hypervisor is reachable by FQDN and the backup server's SSH
   key can log in as root (the libvirt URI defaults to
   `qemu+ssh://root@{fqdn}/system`).

3. Copy `config.example.yaml` to `/etc/ncubed/backup/config.yaml` and fill in
   at least `backup_server.backup.dir` and one cluster.

4. Run the service — directly, or via the systemd units in `deploy/`:

   ```bash
   nc-backup serve-api --config-file /etc/ncubed/backup/config.yaml
   # optional web UI (separate process, same config file):
   nc-backup serve-ui  --config-file /etc/ncubed/backup/config.yaml
   ```

   ```bash
   cp deploy/nc-backup.service deploy/nc-backup-ui.service /etc/systemd/system/
   systemctl enable --now nc-backup.service
   ```

## Transport: HTTPS with mandatory mTLS

The API is served **only** over HTTPS with mutual TLS — no plain HTTP.

- **First boot** generates a PKI (CA, server certificate, and an **admin**
  client certificate) under `tls.dir` (default `/etc/ncubed/backup/tls`) if
  you haven't supplied your own. The admin bundle to keep safe is `admin.crt`
  + `admin.key` + `ca.crt` (private keys are `0600`). To use your own PKI,
  set `tls.cert`, `key` and `ca` (add `ca_key` to allow issuance).
- **Every client must present a certificate** signed by the CA; connections
  without one are rejected at the TLS handshake. `api.allowed_clients`
  optionally restricts which CNs/SANs may connect (empty = any CA-signed
  cert); the admin certificate is always allowed.
- **The local CLI just works** on the server host: `nc-backup client status`
  auto-loads the admin bundle from the default TLS dir and connects to
  `https://localhost:8443`.
- **Remote clients** connect with
  `nc-backup client --url https://host:8443 --cert client.crt --key client.key --cacert ca.crt`.
- **Issuing client certificates** is restricted to the admin certificate from
  localhost:

  ```bash
  nc-backup client clients create --cn dashboard.example --out-dir ./certs --authorize
  ```

  `--authorize` also adds the CN to `api.allowed_clients` (removing it later
  revokes access).

## Everyday use (CLI)

Every API endpoint has a matching `nc-backup client` command. `-v` prints the
underlying API call, `--raw` the raw response body.

```bash
nc-backup client status                      # service + scheduler summary
nc-backup client config get [section]        # read config (secrets redacted)
nc-backup client clusters add --json '{"name": "cluster-a"}'
nc-backup client hypervisors add cluster-a --json '{"name": "hv1", "fqdn": "hv1.example.com"}'
nc-backup client domains cluster-a           # discover libvirt domains to add
nc-backup client vms add cluster-a --json '{"uuid": "...", "schedule": "0 1 * * *"}'

nc-backup client backup <uuid> [--level full|inc|copy|auto]   # manual run
nc-backup client jobs                        # history (newest first)
nc-backup client stream <job-id>             # live output (SSE)
nc-backup client cancel <job-id>

nc-backup client backups list <uuid>         # browse chains
nc-backup client backups get <uuid> <rotation> <chain>
nc-backup client restore <uuid> --output-path /var/lib/libvirt/images/restore [...]
nc-backup client storage                     # volume + per-VM usage
nc-backup client cleanup [--delete]          # retention dry-run / apply
nc-backup client orphans list                # backups whose VM left the config
```

Scheduling is built in (APScheduler cron triggers per VM with misfire
coalescing) — **no cron entries are needed**. A VM without a `schedule` is
only backed up manually.

## Configuration

See [config.example.yaml](config.example.yaml) — one file with the shared
`tls` section, the `backup_server` section (system/backup/runner/
notifications/api/scheduler/clusters) and the `management` UI section. The
API writes config changes back to this file atomically; comments in the
example describe every field.

To run virtnbdbackup from its container instead of a native install, set a
docker template as the runner (placeholders `{backup_dir}`, `{ssh_dir}`,
`{hostname}`, `{uuid}` are substituted):

```yaml
runner:
  backup_command: >-
    docker run --rm -v /run:/run -v /var/tmp:/var/tmp
    -v {backup_dir}:{backup_dir} -v {ssh_dir}:/root/.ssh
    --hostname {hostname} --network host --name nc-backup-{uuid}
    ghcr.io/abbbi/virtnbdbackup virtnbdbackup
  restore_command: >-
    docker run --rm -v /run:/run -v /var/tmp:/var/tmp
    -v {backup_dir}:{backup_dir} -v {ssh_dir}:/root/.ssh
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

## Legacy cron CLI

The original stateless cron script (`main.py` with the flat `hosts:` config)
still exists for older deployments but is superseded by the service. A legacy
flat config file is auto-migrated into the `backup_server` section on first
load by the service.

## Development

```bash
python -m venv .venv && .venv/bin/pip install -e .[dev]
.venv/bin/python -m pytest
```

Tests stub `virtnbdbackup`/`virtnbdrestore` and libvirt discovery — no
hypervisor is needed. `PLAN.md` documents the architecture and its history.
