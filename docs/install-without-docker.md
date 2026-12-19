# Install without Docker

The Docker install ([one host](install-single-host.md),
[separate hosts](install-separate-hosts.md)) does all of this for you. These
are the same steps by hand, as root.

## 1. Tools

On the backup server:

```bash
apt install libvirt-clients          # virsh: discovery and recovery
# virtnbdbackup >= 2.54; the Ubuntu archive lags, so install the pinned .deb:
V=2.55; curl -fsSLO "https://github.com/abbbi/virtnbdbackup/releases/download/v${V}/virtnbdbackup_${V}-1_all.deb"
apt install "./virtnbdbackup_${V}-1_all.deb"
pip install .                        # nc-backup: API, gateway, nbctl
```

## 2. Configs

```bash
install -d -m 700 /etc/ncubed/nc-backup/api /etc/ncubed/nc-backup/gateway
cp api.config.example.yaml     /etc/ncubed/nc-backup/api/config.yaml
cp gateway.config.example.yaml /etc/ncubed/nc-backup/gateway/config.yaml
```

- In the API file, set at least one
  `backup_server.repositories.repositories` entry, and the names the server
  certificate must carry under `tls.server_names` (the name users and gateways
  reach this host by).
- In the gateway file, set a password for each `auth.local.users` entry, or
  remove the entry. The gateway refuses to start with an empty or example
  password.

See [Configuration](configuration.md) for the files and the fixed paths.

## 3. Certificates and SSH key

```bash
nbctl tls init       # the server certificate both services present, + its CA
nbctl pki init       # the client CA + the admin, gateway and metrics client certs
nbctl ssh-key init   # the key the API logs in to hypervisors with
```

All three are idempotent and never overwrite. See
[Certificates](certificates.md).

Link the managed host-key store where `virsh` and `virtnbdbackup` look for
it, so they check the keys you confirm (the Docker image does this at start):

```bash
mkdir -p ~/.ssh && ln -sfn /etc/ncubed/nc-backup/api/qemu-ssh/known_hosts ~/.ssh/known_hosts
```

## 4. Run

```bash
nc-backup serve-api --config-file /etc/ncubed/nc-backup/api/config.yaml
nc-backup serve-gateway --config-file /etc/ncubed/nc-backup/gateway/config.yaml
```

They are separate processes; run them under your service manager. A gateway
on another host gets its backup servers by enrollment: on each backup server
`nbctl pki export-gateway`, on the gateway `nbctl gateway servers add
@<file> --verify`, then restart the gateway. See
[Web UI → Backup servers](web-ui.md#backup-servers).

Then follow the first steps and the DNS and firewall notes of the
[quick install](install-separate-hosts.md#5-first-steps), and prepare the
[hypervisors](hypervisors.md).
