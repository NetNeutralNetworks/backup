# Configuration

Each service has one YAML file:

| File | Docker host path | Example |
|---|---|---|
| `<root>/api/config.yaml` | `../volumes/api/config.yaml` | [api.config.example.yaml](../api.config.example.yaml) |
| `<root>/gateway/config.yaml` | `../volumes/gateway/config.yaml` | [gateway.config.example.yaml](../gateway.config.example.yaml) |

The examples describe every field. `make install` writes minimal files; an
existing file is kept.

- **API config:** `tls`, and `backup_server` with its `config` (system,
  backup, runner, notifications, api), `repositories`, `clusters` and
  `virtual_infrastructure`. The API writes changes made through the API, the
  web UI or `nbctl` back to the file. After a hand edit, restart the API.
- **Gateway config:** `tls`, and `gateway` (listener, sessions, sign-in,
  backup servers, fleet cache). See [Web UI and sign-in](web-ui.md). After a
  hand edit, restart the gateway.

On first start the gateway hashes plaintext passwords and generates
`session_secret`, and writes both back to its file.

## Fixed paths

The files hold no paths for what the service owns. Everything sits under
`<root>`, `/etc/ncubed/nc-backup` by default:

```
<root>/api/config.yaml      API config
<root>/api/pki/             client CA and the admin, gateway and metrics certificates
<root>/api/qemu-ssh/        SSH key and known_hosts for the hypervisors
<root>/api/qemu-tls/        libvirt client certificates, for qemu+tls:// URIs
<root>/tls/                 server.pem, server.key, cacert.pem
<root>/gateway/config.yaml  gateway config
<root>/gateway/mtls/<id>/   the client bundle of each enrolled backup server
```

State (job history, audit log, metrics, gateway sessions, fleet cache) lives
in `/var/lib/nc-backup`.

| Variable | Default | Moves |
|---|---|---|
| `NC_BACKUP_ROOT` | `/etc/ncubed/nc-backup` | the tree above |
| `NC_BACKUP_STATE_DIR` | `/var/lib/nc-backup` | the state |

In Docker these are `../volumes/{api,gateway,tls}` and
`../volumes/state-{api,gateway}` on the host. A config that still holds a
path key (`tls.cert`, `system.pki`, `gateway.state_dir`, `servers[].cert`, …)
is refused at start with the key's fixed location.

These stay configurable: `repositories[].dir`, `system.mount_dir` and
`runner.scratch_dir`.

## Repositories

```yaml
backup_server:
  repositories:
    repositories:
      - { name: primary, dir: /mnt/backup, max_concurrent: 4 }
    default_repository: primary
```

In Docker the API sees the host's `/mnt/nc-backup` as `/mnt/backup`; a
repository there uses the container path. For another disk, bind-mount it in
`compose.override.yaml` and point a repository at its container path.

## virtnbdbackup in a container

To run virtnbdbackup from its own image instead of the installed one, set the
runner commands to a `docker run` template. `{backup_dir}`, `{ssh_dir}`,
`{hostname}` and `{uuid}` are filled in:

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

This is for installs without Docker; the nc-backup image already contains
virtnbdbackup.
