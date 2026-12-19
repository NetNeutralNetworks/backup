# Networking and DNS

## Connections

![Every connection nc-backup makes; optional ones dashed](images/networking.svg)

| From | To | Port | Purpose |
|---|---|---|---|
| Users' browsers | Gateway | 9443/tcp | Web UI (HTTPS) |
| Gateway | Each backup API | 8443/tcp | mTLS, proxied API calls and the fleet cache |
| Gateway | OIDC provider | 443/tcp | Only with OIDC sign-in: discovery, token exchange and refresh |
| Backup API | Each hypervisor | 22/tcp | SSH: libvirt (`qemu+ssh://`), `rbd`, `qemu-img`, and virtnbdbackup's own session. Needed with `qemu+tls://` too |
| Backup API | Each hypervisor | 20000-20099/tcp | NBD data channel, one port per running backup or restore |
| Backup API | Each hypervisor | 16514/tcp | Only for `qemu+tls://` URIs: libvirt over TLS |
| Backup API | CloudStack management server | its `url` (HTTPS) | Only for CloudStack zones |
| Backup API | `api.atlassian.com` | 443/tcp | Only with Jira Service Management alerts |
| `nbctl` on another host | Backup API | 8443/tcp | Optional remote admin |
| Prometheus | Backup API | 8443/tcp | Optional metrics scrape |

The NBD range is `system.nbd_port_first`..`nbd_port_last` in the API config.
Nothing connects to the backup API except the gateway, `nbctl` and
Prometheus, and the API accepts only its own client certificates (see
[Certificates](certificates.md)). Keep 8443 closed to everything else.

## Names

Every connection above uses a name, and two kinds of check depend on it:

- **Resolution.** The connecting side resolves the name: through DNS, the
  host's `/etc/hosts`, or `extra_hosts` in Docker.
- **Certificates.** The gateway checks the backup API's certificate against
  the name in the server's URL, and browsers check the gateway's certificate
  against the name they typed. A name the certificate does not carry fails,
  even if it resolves. The names come from `tls.server_names`; see
  [Changing names](certificates.md#changing-names).

| Name | Resolved by | Set by |
|---|---|---|
| The gateway's FQDN | Users' browsers | `FQDN=` at install |
| A backup server's FQDN | The gateway | `FQDN=` at install on that server; the enrolled URL uses it |
| `nc-backup-api` | The gateway, on one host | Docker's network; nothing to set up |
| Each hypervisor's FQDN | The backup API | The hypervisor's `fqdn` in the cluster, used in its libvirt URI |
| The name `virsh hostname` reports on each hypervisor | The backup API | The hypervisor's own host name: virtnbdbackup opens its own SSH session to it. Needed even when the cluster connects by address |
| CloudStack host names | The backup API | Reported by CloudStack; set the cluster's `address: ip` to connect by address instead |
| The CloudStack management server | The backup API | Its `url` in `virtual_infrastructure` |
| The OIDC issuer's host | The gateway | `auth.oauth.issuer` |

Hypervisors resolve no names for nc-backup: every connection starts at the
API.

### Docker

The containers use the host's resolvers, so a name the host resolves through
DNS works in them too. Names that exist only in the host's `/etc/hosts` do
not: Docker does not copy that file into containers. Check from inside:

```bash
docker exec nc-backup-api getent hosts hv1.example.com
docker exec nc-backup-gateway getent hosts backup1.example.com
```

Without DNS, add fixed entries in `compose.override.yaml` next to
`compose.yaml`. `make` runs plain `docker compose`, which merges that file;
git does not track it.

```yaml
services:
  nc-backup-api:
    extra_hosts:
      - "hv1.example.com:192.0.2.21"
      - "hv2.example.com:192.0.2.22"
  nc-backup-gateway:
    extra_hosts:
      - "backup1.example.com:192.0.2.10"
      - "idp.example.com:192.0.2.30"
```

List only the services the host runs. Apply with `sudo make up`; it
recreates the changed containers, which ends running backups and restores, so
do it while none run.

Browsers need their own entry, in DNS or in the workstation's hosts file.

## Encryption

| Connection | Protected by |
|---|---|
| Browser → gateway | HTTPS, the [server certificate](certificates.md#the-server-certificate) |
| Gateway, `nbctl`, Prometheus → backup API | Mutual TLS, always; see [Certificates](certificates.md) |
| Backup API → hypervisor, management | SSH, or libvirt's TLS for `qemu+tls://` |
| Backup API → hypervisor, NBD disk data | **Unencrypted by default**; TLS with `nbd_tls: true` |

The NBD channel carries the disks' contents. Keep it on a trusted network, or
set `nbd_tls: true` on the hypervisor in its cluster:

- **On the hypervisor**, qemu serves NBD with the certificate in
  `/etc/pki/qemu`: `ca-cert.pem`, `server-cert.pem` and `server-key.pem`,
  libvirt's defaults. The certificate must name the address NBD connects to:
  the hypervisor's `nbd_ip`, else its `fqdn`.
- **On the backup server**, the client certificate goes in
  `<root>/api/qemu-tls/` (`clientcert.pem`, `clientkey.pem`, `cacert.pem`),
  issued by a CA the hypervisor trusts. These are the files `qemu+tls://` uses,
  and the image points libnbd at the same directory.

On CloudStack KVM hosts, link `/etc/pki/qemu` to the host certificate the
agent keeps, and issue the client certificate from CloudStack's CA: see
[Host requirements](cloudstack.md#host-requirements).

## Prometheus

Scrape `GET /api/v1/metrics/prometheus` on each backup API with the metrics
client certificate. `pki init` writes it to `<root>/api/pki/`
(`../volumes/api/pki/` in Docker). Copy the certificate, its key and the
server CA to the Prometheus host:

```yaml
scrape_configs:
  - job_name: nc-backup
    scheme: https
    metrics_path: /api/v1/metrics/prometheus
    tls_config:
      ca_file: /etc/prometheus/nc-backup/cacert.pem          # <root>/tls/cacert.pem
      cert_file: /etc/prometheus/nc-backup/nc-backup-metrics.pem
      key_file: /etc/prometheus/nc-backup/nc-backup-metrics.key
    static_configs:
      - targets: ["backup1.example.com:8443"]
```

The metrics certificate can read metrics and nothing else.
