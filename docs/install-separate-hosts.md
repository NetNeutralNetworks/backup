# Quick install: separate hosts

Each **backup server** runs the backup API near its hypervisors. One
**gateway host** runs the web UI and reaches every backup server over mTLS on
port 8443. A gateway can serve many backup servers.

![One gateway host serving two backup servers, each next to its own hypervisors](images/install-separate-hosts.svg)

This guide uses these example names:

| Host | Role | Name |
|---|---|---|
| Backup server | `ROLE=api` | `backup1.example.com` |
| Gateway host | `ROLE=gateway` | `backup-ui.example.com` |

For everything on one host, see
[Quick install: one host](install-single-host.md).

## Before you start

- Ubuntu hosts with root access. `make install` installs Docker if it is
  missing.
- On the backup server, backup storage mounted at `/mnt/nc-backup`, or that
  path left free for `make install` to create.
- Each host's name, decided before installing: it goes into that host's
  server certificate. See [Names and DNS](#names-and-dns).

## 1. Install the backup server

On `backup1.example.com`:

```bash
mkdir -p /opt/ncubed/servers/nc-backup/app
cd /opt/ncubed/servers/nc-backup/app
git clone https://github.com/NetNeutralNetworks/backup.git .
sudo make install ROLE=api FQDN=backup1.example.com
```

The server certificate carries `backup1.example.com`. The gateway will reach
the API by that name, so it must be the name the gateway host resolves to this
host. To have the gateway use an IPv4 address instead, give that address as
`FQDN`.

Allow port 8443/tcp from the gateway host.

## 2. Install the gateway host

On `backup-ui.example.com`:

```bash
mkdir -p /opt/ncubed/servers/nc-backup/app
cd /opt/ncubed/servers/nc-backup/app
git clone https://github.com/NetNeutralNetworks/backup.git .
sudo make install ROLE=gateway FQDN=backup-ui.example.com
```

It prints the web UI's `admin` password **once**. Note it.

Allow port 9443/tcp from the users.

## 3. Check that the gateway resolves the backup server

On the gateway host:

```bash
docker exec nc-backup-gateway getent hosts backup1.example.com
```

It must print the backup server's address. If it prints nothing, add a DNS
record, or a fixed entry in `compose.override.yaml` next to `compose.yaml` on
the gateway host (`make` merges it; git does not track it):

```yaml
services:
  nc-backup-gateway:
    extra_hosts:
      - "backup1.example.com:192.0.2.10"
```

Then `sudo make up` to recreate the gateway container.

## 4. Enroll the backup server in the gateway

Enrollment gives the gateway the backup server's URL, the CA to verify it by,
and a client certificate to sign in with. It travels as one string that
**holds a private key**: move it over SSH, don't paste it into chat or tickets.

Straight from one host to the other, if your SSH user is in the `docker` group
on the backup server:

```bash
# on the gateway host
ssh backup1.example.com docker exec nc-backup-api nbctl pki export-gateway --stdout \
  | sudo docker exec -i nc-backup-gateway nbctl gateway servers add - --verify
```

Or in two steps: print the string on the backup server with
`sudo docker exec nc-backup-api nbctl pki export-gateway --stdout`, then on
the gateway host run
`sudo docker exec -i nc-backup-gateway nbctl gateway servers add - --verify`,
paste it and press Ctrl-D. An admin can also paste it in the web UI:
**Backup servers → Add backup server**.

`--verify` should report `mTLS accepted ... (403 without a user assertion is
expected)`. Then restart the gateway to load the server:

```bash
sudo make restart
```

Repeat steps 1, 3 and 4 for each further backup server.

## 5. First steps

1. **Trust the certificate.** The web UI's certificate is signed by a CA
   generated on the gateway host: `../volumes/tls/cacert.pem` there. Import it
   into the browsers' or the OS's trust store. See
   [Certificates](certificates.md).
2. **Sign in** at `https://backup-ui.example.com:9443` as `admin`.
3. **Give each backup server access to its hypervisors.** Open the server on
   **Backup servers**, show its **SSH key** and add it to root's
   `authorized_keys` on its hypervisors. See [Hypervisors](hypervisors.md).
4. **Add clusters, hypervisors and VMs** on the **Virtual infrastructure**
   page, with that backup server selected.

## 6. First backup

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
| Users' browsers | `backup-ui.example.com` → the gateway host | The web UI. The gateway's certificate carries this name. |
| The gateway container | `backup1.example.com` → the backup server | The enrolled URL. The backup server's certificate carries this name, and the gateway checks it. |
| The gateway container | The OIDC provider's host | Only with OIDC sign-in. |
| Each API container | Its hypervisors' FQDNs | SSH and the NBD data channel. |
| Each API container | The name `virsh hostname` reports on each of its hypervisors | virtnbdbackup's own SSH session. Often the same as the FQDN. |
| Each API container | The CloudStack management server | Only with CloudStack. |

The containers use their host's DNS resolvers. Without DNS, use
`extra_hosts` as in step 3, on the host whose container needs the name; for
hypervisors that is the backup server:

```yaml
services:
  nc-backup-api:
    extra_hosts:
      - "hv1.example.com:192.0.2.21"
```

**The name must match the certificate.** The gateway verifies the backup
server's certificate fully, hostname included, and the backup server only
accepts requests for its own certificate names. A gateway reaching
`backup1.example.com` by another name or a bare IP fails, unless that name or
IP is also in the backup server's certificate. To add one later, see
[Certificates → Changing names](certificates.md#changing-names).

## Firewall

| Port | From | To | |
|---|---|---|---|
| 9443/tcp | Users | Gateway host | Web UI |
| 8443/tcp | Gateway host | Each backup server | API over mTLS |
| 22/tcp | Each backup server | Its hypervisors | SSH |
| 20000-20099/tcp | Each backup server | Its hypervisors | NBD data channel |

All connections are listed in [Networking and DNS](networking.md).

## Next

- [Web UI and sign-in](web-ui.md): more users, or OIDC sign-in.
- [Operations](operations.md): updates and backing up nc-backup itself, on
  each host.
