# Networking and DNS

## Connections

| From | To | Port | Purpose |
|---|---|---|---|
| Users' browsers | Gateway | 9443/tcp | Web UI (HTTPS) |
| Gateway | Each backup API | 8443/tcp | mTLS, proxied API calls and the fleet cache |
| Gateway | OIDC provider | 443/tcp | Only with OIDC sign-in: discovery, token exchange and refresh |
| Backup API | Each hypervisor | 22/tcp | SSH: libvirt (`qemu+ssh://`), `rbd`, `qemu-img` |
| Backup API | Each hypervisor | 20000-20099/tcp | NBD data channel, one port per running backup or restore |
| Backup API | Each hypervisor | 16514/tcp | Only for `qemu+tls://` URIs instead of SSH |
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
| CloudStack host names | The backup API | Reported by CloudStack; set the cluster's `address: ip` to use addresses instead |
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

List only the services the host runs. Apply with `sudo make up`; it recreates the changed containers, which ends running
backups and restores, so do it while none run.

Browsers need their own entry, in DNS or in the workstation's hosts file.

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
