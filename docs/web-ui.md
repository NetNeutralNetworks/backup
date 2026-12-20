# Web UI and sign-in

The gateway serves the web UI on port 9443 and forwards its requests to the
backup servers over mTLS. Certificates and keys stay on the gateway host; the
browser holds only a session cookie.

Its settings are in the gateway config, `../volumes/gateway/config.yaml` in
Docker; [gateway.config.example.yaml](../gateway.config.example.yaml)
describes every field. After an edit, restart the gateway:
`sudo docker restart nc-backup-gateway` restarts it alone, without touching
running backups.

## Roles

Each user gets one role on the backup servers:

| Role | Can |
|---|---|
| `viewer` | Read everything but the audit log; secrets stay masked |
| `operator` | Also run and cancel backups and restores, browse files, manage clusters, hypervisors and VMs, delete chains and scan host keys |
| `admin` | Everything: configuration, secrets, host-key trust, the audit log, purging backups, enrolling backup servers |

A role is a set of permissions:

| Permission | Allows | viewer | operator | admin |
|---|---|:-:|:-:|:-:|
| `all.read` | Read everything except the audit log | ✓ | ✓ | ✓ |
| `metrics.read` | Charts and metrics | ✓ | ✓ | ✓ |
| `backup.run` | Run backups and verifies | | ✓ | ✓ |
| `restore.run` | Restore | | ✓ | ✓ |
| `mount.run` | Browse and download files from backups | | ✓ | ✓ |
| `job.cancel` | Cancel jobs | | ✓ | ✓ |
| `catalog.delete` | Delete chains, run retention cleanup | | ✓ | ✓ |
| `inventory.write` | Change clusters, hypervisors and VMs | | ✓ | ✓ |
| `hostkey.scan` | Collect hypervisor host keys | | ✓ | ✓ |
| `hostkey.trust` | Confirm or reject host keys | | | ✓ |
| `catalog.purge` | Delete a VM's last chain, prune orphaned backups | | | ✓ |
| `config.admin` | Change the configuration and the repositories | | | ✓ |
| `audit.read` | Read the audit log | | | ✓ |

**Custom roles** go in each backup server's API config, and the backup server
enforces them. A role named like a built-in one replaces it, except `admin`:

```yaml
backup_server:
  config:
    api:
      rbac:
        roles:
          auditor: [all.read, audit.read]
```

Give the role to users in the gateway: a local user's `role`, or an OIDC group
in `group_roles`. Define it on every backup server those users reach; a
server that lacks it refuses them.

## Local users

```yaml
gateway:
  auth:
    mode: local
    local:
      users:
        - { username: admin, password: "<a long password>", role: admin }
        - { username: alice, password: "<a long password>", role: operator }
```

- A plaintext password is hashed (PBKDF2) and written back to the file on the
  next start. A hash in the form `pbkdf2_sha256$<iterations>$<salt>$<hash>` is
  also accepted.
- The gateway refuses to start with an empty password, `changeme` or a similar
  placeholder.
- Changing or removing a user, or their role, ends that user's sessions.
- Failed password sign-ins are throttled and audited.

## OIDC sign-in

```yaml
gateway:
  auth:
    mode: oauth
    oauth:
      issuer: "https://idp.example.com/realms/main"
      client_id: "nc-backup"
      client_secret: "<secret>"
      redirect_base: "https://backup-ui.example.com:9443"
      scopes: [openid, email, profile, offline_access]
      groups_claim: groups
      group_roles: { backup-admins: admin, backup-operators: operator }
      default_role: viewer          # omit to refuse users in no mapped group
```

At the provider, register a confidential client with the redirect URI
`{redirect_base}/auth/callback`, e.g.
`https://backup-ui.example.com:9443/auth/callback`.

- `issuer` must match the provider's discovery document exactly, and every
  endpoint must be HTTPS.
- `scopes` must include `openid`; the provider must return a signed ID token.
  `offline_access` requests a refresh token, so sessions can outlive the
  access token. The provider may decline; the gateway then logs a warning and
  the session ends when the access token expires.
- The gateway needs an ID token in each refresh response too, to check the
  user's groups again. OIDC lets a provider leave it out; most return one when
  `openid` is in the scopes, but check yours. Without one, the session ends at
  the first refresh and the user signs in again.
- The role is mapped from `groups_claim` at sign-in and again on every refresh.
  The first group in `group_roles` that matches wins.
- The web UI shows a user's email. When the provider marks the email
  unverified or sends none, it shows the username (`preferred_username`), else
  the full name (`name`), else the subject id. Audit entries and the role
  assertions to the backup servers carry the subject id as well; the audit
  table shows the name, and an entry's detail the whole value.
- The audit log names a VM where an entry's target is one; the id is kept
  beside it.
- The gateway uses PKCE and checks the ID token's issuer, audience, nonce and
  signature.

**Break-glass.** Users under `local.users` stay available with OIDC: the
sign-in page always offers them under **Break-glass login**, below the
provider's button. It is the way in when the provider is unreachable, for example during a DNS
outage. Keep one admin there. Their sign-ins are audited as `breakglass`.

**Provider outages.** A signed-in session keeps working until its access
token expires; the gateway retries the refresh meanwhile.

Changing `issuer`, `client_id`, `groups_claim`, `group_roles` or
`default_role` ends every OIDC session.

## Sessions

| Setting | Default | |
|---|---|---|
| `session_idle_timeout_minutes` | 30 | Sign in again after this long without activity. 0 turns it off. |
| `session_max_hours` | 12 | Sign in again after this long, however active. |

Sessions are stored on the gateway; the cookie holds only an id, signed with
`session_secret`. The secret is generated on first start. Changing it ends
every session.

## Backup servers

**Backup servers** lists every enrolled backup server and its status. Admins
can:

- **Add backup server:** paste an enrollment string from
  `nbctl pki export-gateway` on the backup server.
- **Edit** a server's name or URL, or paste a fresh enrollment string to
  replace its certificates.
- **Remove** a server, after typing its id.

The same from the CLI on the gateway host:

```bash
sudo docker exec -i nc-backup-gateway nbctl gateway servers add - --verify   # paste, Ctrl-D
sudo docker exec nc-backup-gateway nbctl -t gateway servers list
sudo docker exec nc-backup-gateway nbctl gateway servers rm backup1.example.com
```

- `--id`, `--label` and `--url` override the values in the string. The URL's
  host must be one of the backup server's certificate names.
- A server is refused if its id, URL or CA is already enrolled. `--force`
  allows a second server with the same CA.
- `--verify` connects to the server with the new certificate. It reports a
  403, which is expected: only the running gateway can sign user requests.

A change takes effect when the gateway restarts. Until then a banner on every
page says a restart is needed.

The enrollment string holds a private key. Move it over SSH and delete any
file with it afterwards.

## Pages

The **backup server scope** at the top of the sidebar shows one server or all
of them on every page.

- **Dashboard:** protection, storage, backup success, upcoming runs and recent
  activity.

  ![Dashboard](images/dashboard.png)

- **Fleet settings:** set notifications, retention and tunables on many
  servers at once; shows which servers differ. Admins only.
- **Backup servers:** each server's status. Open one for its overview (SSH
  key, client certificates, listener) and its configuration; only admins can
  change it.
- **Repositories:** usage per repository and per VM, retention cleanup.
- **Metrics:** backup activity, the backup servers' host and service load,
  and repository usage over time. A server's own page adds disks, network and
  backup performance.

  ![Metrics](images/metrics.png)

- **Virtual infrastructure:** KVM clusters and CloudStack zones with their
  hypervisors and VMs. Protect VMs from the cluster's libvirt domains; scan and
  confirm host keys.

  ![Virtual infrastructure](images/virtual-infrastructure.png)

- **VMs:** each VM's location, backups, manual backup, restore and settings.
  Orphaned backups (of removed VMs) are listed here too.

  ![VM detail](images/vm-detail.png)

- **Jobs:** history, live logs, cancel, and active file-restore mounts.

  ![Jobs](images/jobs.png)

- **Scheduled:** each VM's next run and the pending one-off backups.
- **Audit:** who changed what. Admins only.

The theme follows the OS until you pick light or dark in the user menu.

## Development mode

`auth.mode: none` turns sign-in off and gives every request `auth.dev_role`.
The gateway accepts that only from loopback clients. Do not use it in
production.
