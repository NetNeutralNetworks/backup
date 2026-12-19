# Quick install: one host

The backup API and the web UI (gateway) run as two containers on one host. The
gateway reaches the API over the Docker network; users reach the web UI on
port 9443.

![The gateway and the backup API on one host, reaching the hypervisors over SSH and NBD](images/install-single-host.svg)

For backup servers and the web UI on different hosts, see
[Quick install: separate hosts](install-separate-hosts.md).

## Before you start

- An Ubuntu host with root access. `make install` installs Docker if it is
  missing.
- Backup storage mounted at `/mnt/nc-backup`, or that path left free for
  `make install` to create.
- A name for the host, e.g. `backup.example.com`, which users type in the
  browser. It goes into the server certificate, so pick it before installing.
- DNS, or `extra_hosts` instead: see [Names and DNS](#names-and-dns).

## Install

```bash
mkdir -p /opt/ncubed/servers/nc-backup/app
cd /opt/ncubed/servers/nc-backup/app
git clone https://github.com/NetNeutralNetworks/backup.git .
sudo make install ROLE=all FQDN=backup.example.com
```

`make install`:

- installs Docker, and loads the `nbd` module for file-restore mounts (also at
  boot);
- creates `../volumes` (configs, certificates, state) and `/mnt/nc-backup`;
- writes `../volumes/api/config.yaml` and `../volumes/gateway/config.yaml`
  (existing files are kept);
- starts both containers. On first start they generate the certificates, the
  API's SSH key and the gateway's session secret;
- enrolls the local API in the gateway as server `local`.

It prints the web UI's `admin` password **once**. Note it.

`ROLE=all` is saved in `../env/.env`; later `make` commands use it.

## First steps

1. **Trust the certificate.** The web UI's certificate is signed by a CA
   generated on this host: `../volumes/tls/cacert.pem`. Import it into the
   browsers' or the OS's trust store, or the browser warns on every visit.
   See [Certificates](certificates.md).
2. **Sign in** at `https://backup.example.com:9443` as `admin`.
3. **Give the API access to the hypervisors.** Show its SSH public key with
   **Backup servers → Open → SSH key**, or with
   `docker exec nc-backup-api nbctl ssh-key show`, and add it to root's
   `authorized_keys` on every hypervisor. See [Hypervisors](hypervisors.md)
   for the firewall ports and host keys.
4. **Add a cluster and its hypervisors** on the **Virtual infrastructure**
   page. Confirm each hypervisor's host key when the page asks.
5. **Add VMs** with **Add VMs** on the cluster, and give them a schedule.

## First backup

Check the setup end to end with one VM before relying on the schedule:

1. On **VMs**, click **Schedule backup** on the VM and run it **Now**.
2. Follow it on **Jobs**: open the job for its live log. The first backup of a
   VM is a full. A verify of the new backup follows, unless **Verify after
   backup** is off.
3. The VM's page then shows **Last backup** and **Last verify** succeeded, and
   the storage it uses.
4. Test a restore: **Restore…** on the VM's page, as a new VM under a new
   name. Start it, check it, then delete it. Or restore a few files from the
   backup. See [Restore](restore.md).

Problems at this point are mostly names, ports or host keys; see
[Troubleshooting](troubleshooting.md).

## Names and DNS

| Who | Must resolve | Why |
|---|---|---|
| Users' browsers | `backup.example.com` → this host | The web UI. Use the name given at install: the certificate carries it. |
| The API container | Each hypervisor's FQDN | SSH and the NBD data channel. |
| The API container | The name `virsh hostname` reports on each hypervisor | virtnbdbackup's own SSH session. Often the same as the FQDN. |
| The API container | The CloudStack management server | Only with CloudStack. |
| The gateway container | The OIDC provider's host | Only with OIDC sign-in. |
| The gateway container | `nc-backup-api` | Docker's network does this; nothing to set up. |

The containers use the host's DNS resolvers. Check a name from inside a
container:

```bash
docker exec nc-backup-api getent hosts hv1.example.com
```

**Without DNS**, give the containers fixed entries in `compose.override.yaml`
next to `compose.yaml`. `make` runs plain `docker compose`, which merges that
file; it is not tracked by git.

```yaml
services:
  nc-backup-api:
    extra_hosts:
      - "hv1.example.com:192.0.2.21"
      - "hv2.example.com:192.0.2.22"
```

Apply it with `sudo make up` while no backup or restore runs: it recreates
the changed container. Browsers need their own entry, in DNS or in the
workstation's hosts file.

## Firewall

| Port | From | To | |
|---|---|---|---|
| 9443/tcp | Users | This host | Web UI |
| 8443/tcp | Remote `nbctl`, Prometheus | This host | Optional: the gateway uses the Docker network |
| 22/tcp | This host | Hypervisors | SSH |
| 20000-20099/tcp | This host | Hypervisors | NBD data channel, one port per running backup or restore |

All connections are listed in [Networking and DNS](networking.md).

## Next

- [Web UI and sign-in](web-ui.md): more users, or OIDC sign-in.
- [Operations](operations.md): updates and backing up nc-backup itself.
