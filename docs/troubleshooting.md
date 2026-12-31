# Troubleshooting

Commands run on the Docker host, in the repository
(`/opt/ncubed/servers/nc-backup/app`).

## Where to look

| Where | Shows |
|---|---|
| `sudo make ps` | Container state and health |
| `sudo make logs` | Both services' logs; `SERVICE=nc-backup-api` or `nc-backup-gateway` for one |
| **Jobs** page | Every job's status, error and log |
| `sudo docker exec nc-backup-api nbctl -t jobs list --status failed` | Failed jobs |
| `sudo docker exec nc-backup-api nbctl jobs get <job-id>` | One job: its `error` and the commands it ran |
| `sudo docker exec nc-backup-api nbctl jobs log <job-id>` | Its full log, also in `<repository>/<uuid>/logs/<job-id>.log` |
| **Audit** page, `nbctl audit` | Who changed what; the **Sign-in** tab has gateway sign-ins and ended sessions |

A failed backup's `error` names the cause and the fix where nc-backup
recognises it; see [Backup errors](#backup-errors).

## `git pull` fails with `Permission denied (publickey)`

```
git@github.com: Permission denied (publickey).
fatal: Could not read from remote repository.
```

The checkout was cloned over SSH and the host has no GitHub key. The
repository is public; switch it to HTTPS:

```bash
git remote set-url origin https://github.com/NetNeutralNetworks/backup.git
sudo make update
```

Use `sudo git …` if root owns the checkout.

## A backup server shows as unreachable

The **Backup servers** page shows it as `unreachable` with the error; proxied
pages return `upstream backup API unreachable: …`. Check from the gateway:

```bash
sudo docker exec nc-backup-gateway nbctl -t gateway servers list
```

- **`bundle: MISSING`**: its enrollment files in
  `../volumes/gateway/mtls/<id>/` (`client.pem`, `client.key`, `cacert.pem`)
  are gone or unreadable. The gateway log says
  `gateway: server '<id>' has no usable mTLS bundle in …`. Re-enroll it.
- **`certificate verify failed: unable to get local issuer certificate`**: the
  backup server's certificate was reissued under a new CA. Re-enroll it.
- **`Hostname mismatch`**: see
  [Certificate name mismatch](#certificate-name-mismatch).
- **Connection refused or timed out**: the API is down (`sudo make ps` on the
  backup server), 8443/tcp is blocked, or the gateway cannot resolve the name
  (see [Name resolution](#name-resolution-in-the-containers)).
- **`restart required`**: an enrollment was changed; restart the gateway.

**Re-enroll**, on the gateway host (the id is the one `servers list` shows):

```bash
sudo docker exec nc-backup-gateway nbctl gateway servers rm backup1.example.com
ssh backup1.example.com docker exec nc-backup-api nbctl pki export-gateway --stdout \
  | sudo docker exec -i nc-backup-gateway nbctl gateway servers add - --verify
sudo docker restart nc-backup-gateway
```

On a single host, run it in the API container:

```bash
sudo docker exec nc-backup-api sh -c 'nbctl gateway servers rm local &&
  nbctl pki export-gateway --url https://nc-backup-api:8443 --id local --stdout |
  nbctl gateway servers add - --verify'
sudo docker restart nc-backup-gateway
```

`--verify` connects with the new certificate: `verify: mTLS accepted by …
(403 without a user assertion is expected)` means it works;
`verify: could not reach …: <error>` names the problem (the server is added
anyway). `add` refuses an id, URL or CA already enrolled and names it;
`servers rm` that one first.

## Certificate name mismatch

**Gateway → API.** The server's status, or `--verify`, shows
`certificate verify failed: Hostname mismatch, certificate is not valid for
'backup1.example.com'`. Enrollment refuses such a URL up front:
`url host '…' is not one of the backup server's certificate names (…)`.

**Browser → gateway.** `NET::ERR_CERT_COMMON_NAME_INVALID` (Chrome) or
`SSL_ERROR_BAD_CERT_DOMAIN` (Firefox). An untrusted CA shows
`NET::ERR_CERT_AUTHORITY_INVALID` or `SEC_ERROR_UNKNOWN_ISSUER` instead: import
`../volumes/tls/cacert.pem` ([Trusting it in
browsers](certificates.md#trusting-it-in-browsers)).

The certificate lacks the name the client uses. See which names it has:

```bash
sudo openssl x509 -in ../volumes/tls/server.pem -noout -ext subjectAltName
```

Add the name to `tls.server_names` and reissue: [Changing
names](certificates.md#changing-names). Reissuing creates a new CA, so
gateways re-enroll the server and browsers trust the new `cacert.pem`.

## Name resolution in the containers

A job or hypervisor shows `ssh: Could not resolve hostname hv1.example.com`,
or virtnbdbackup's log `Unable to connect: [Errno -2] Name or service not
known`. The containers do not see the host's `/etc/hosts`. Check from inside:

```bash
sudo docker exec nc-backup-api getent hosts hv1.example.com
sudo docker exec nc-backup-gateway getent hosts backup1.example.com
```

The API must resolve each hypervisor's `fqdn` and also the name
`virsh hostname` reports on it, which virtnbdbackup connects to on its own.
Run `virsh hostname` on the hypervisor and check that name too.

Fix it in DNS, or with `extra_hosts` in `compose.override.yaml`, then
`sudo make up` while no job runs. See [Networking and DNS](networking.md#docker).

## Host key not trusted or changed

A job or hypervisor shows `SSH host key not trusted for hypervisor(s): hv1 —
scan and confirm it first`. The API trusts a hypervisor only after an admin
confirms its key.

```bash
sudo docker exec nc-backup-api nbctl hostkeys scan --cluster cluster-a
sudo docker exec nc-backup-api nbctl hostkeys pending
sudo docker exec nc-backup-api nbctl hostkeys confirm SHA256:...
```

Check each fingerprint on the hypervisor first
(`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`).

A pending key with `"status": "changed"` differs from the trusted one;
`scan` and `pending` print `WARNING: host key CHANGED for … trusted …,
offered … — possible MITM`. Confirm it only if the hypervisor was
reinstalled or its keys were replaced; confirming replaces the old key.
Otherwise drop it: `nbctl hostkeys reject --host hv1.example.com`.

virtnbdbackup's own session (to the `virsh hostname` name) refuses a key that
differs from a trusted one for that name: `Host key for server '…' does not
match`. Update that name's line in `../volumes/api/qemu-ssh/known_hosts`. See
[Host keys](hypervisors.md#host-keys).

## SSH login to a hypervisor refused

`Permission denied (publickey)` in a job or hypervisor status. Add the API's
public key to root's `authorized_keys` on the hypervisor:

```bash
sudo docker exec nc-backup-api nbctl ssh-key show
```

## NBD connection fails

The job log repeats `Waiting for NBD Server connection, Retry: N [Unable to
connect nbd server: …]` and ends with `Timeout during connection to NBD server
backend.`

- **Firewall.** The backup server must reach the hypervisor's `nbd_ip` (else
  its `fqdn`) on every port in `system.nbd_port_first`..`nbd_port_last`
  (20000-20099 by default). From the backup server,
  `nc -zv hv1.example.com 20000` should answer `Connection refused` (or
  succeed), not time out.
- **`nbd_tls: true`.** The hypervisor's `/etc/pki/qemu/server-cert.pem` must
  name `nbd_ip` (else `fqdn`), and `../volumes/api/qemu-tls/` must hold
  `clientcert.pem`, `clientkey.pem` and `cacert.pem` from a CA the hypervisor
  trusts. See [Encryption](networking.md#encryption).

**Port in use.** A port taken on the hypervisor is skipped, and a collision
at start is retried once on another port. If that fails too, the error says
`the NBD data-channel port was already in use on the hypervisor`. Look for a
stranded listener there:

```bash
sudo ss -ltnp '( sport >= :20000 and sport <= :20099 )'
```

`no free NBD port in 20000-20099` means every port is in use by running jobs
or by listeners on the hypervisor: stop the stranded ones, or widen the range
(and the firewall).

## `Failed to bind socket` (AppArmor on the hypervisor)

The error reads `qemu could not create its NBD socket under /var/tmp (an
apparmor denial on the hypervisor)`. The hypervisor's AppArmor profile for qemu
blocks the file. On the hypervisor:

```bash
sudo mkdir -p /etc/apparmor.d/abstractions/libvirt-qemu.d
printf '/var/tmp/virtnbdbackup.* rw,\n/var/tmp/backup.* rw,\n' \
  | sudo tee /etc/apparmor.d/abstractions/libvirt-qemu.d/virtnbdbackup
sudo systemctl reload apparmor
```

The backup server's own container runs `apparmor:unconfined` with
`SYS_ADMIN` and `/dev` bound in, for file-restore mounts. A
`compose.override.yaml` that drops these breaks mounts, not backups.

## File-restore mounts fail

- `/dev/nbdN is missing — is the nbd kernel module loaded (modprobe nbd
  max_part=16) and /dev/nbd* exposed to the container?`: run
  `sudo modprobe nbd max_part=16` on the backup server. `make install` sets
  it up to load at boot (`/etc/modules-load.d/nc-backup.conf`,
  `/etc/modprobe.d/nc-backup.conf`).
- `no browsable filesystem found in the backup image`, with `lsblk saw:`
  listing only the whole disk: `nbd` was loaded without partition support.
  `cat /sys/module/nbd/parameters/max_part` prints `0`. Reboot, or with no
  mount open: `sudo modprobe -r nbd && sudo modprobe nbd max_part=16`. The
  same error with partitions listed means the guest uses LVM, LUKS or swap
  only, which mounts skip.
- `no free NBD device for a new mount; close an existing one first`: close one
  with **Close mount** on its page, or `nbctl mounts close <mount-id>`.

## Broken incremental chain

A failed, cancelled or interrupted backup leaves the chain suspect. nc-backup
cleans up the hypervisor (aborts the libvirt job, deletes the VM's checkpoints
and leftover `virtnbdbackup.*` bitmaps, empties its checkpoint store), and the
VM's next backup is a full in a new chain. The earlier chains stay
restorable. A cancelled incremental that undid its own checkpoint is not
broken; the next run continues the chain. See [Backups](backups.md).

To start a new chain now:

```bash
sudo docker exec nc-backup-api nbctl backup <uuid> --level full
```

## A `schedule` or `rotation` is refused

A config with a refused cron expression does not load; the error names the
expression. [Scheduling](backups.md#scheduling) lists what is refused. Write it
another way:

| Refused | Write |
|---|---|
| A range of one value (`mon-mon`, `5-5`) | The value (`mon`, `5`) |
| A year field (`0 0 1 1 * 0 2027`) | Five fields, or six with seconds for a `rotation` |
| Day-of-month and day-of-week together | One of them, the other `*` |
| A random time (`R`) | The time |

## Backup errors

nc-backup recognises these in a job's log and puts the fix in its `error`:

| Log text | Cause and fix |
|---|---|
| `cannot acquire state change lock` | A stale libvirt job. Aborted and retried once automatically; if it persists, check `virsh domjobinfo <domain>` for a migration or other backup. |
| `Bitmap already exists` | A leftover bitmap. Removed and retried once automatically; otherwise remove it as the error says, then run a full. |
| `dirty bitmaps in qcow2 v2 files` | The image cannot hold bitmaps. `qemu-img amend -o compat=1.1 <image>`, or set the VM's type to `copy`. |
| `does not support required backup features` | The hypervisor's libvirt lacks backup support. Enable it, or use `copy`. |
| `not found in backing chain` | libvirt checkpoints without bitmaps. `virsh checkpoint-delete <domain> --checkpointname <cp> --metadata`, then a full. |
| `missing or broken bitmap`, `Failed to redefine checkpoints` | A saved checkpoint's bitmap is gone. Remove `<repository>/<uuid>/checkpoints`, then a full; use `copy` for images without bitmaps. |
| `nbd_pread: … Connection timed out`, `Error in the pull function` | The NBD connection to the hypervisor was lost or stalled longer than `runner.nbd_timeout` (120 s). Check the network to the hypervisor's NBD address, then run the job again. |
| `Bitmap inconsistency detected` | virtnbdbackup falls back to a full itself; if it recurs, delete the libvirt checkpoints (`virsh checkpoint-delete … --metadata`), then a full. |

## Repository out of space

A backup fails at start with `insufficient free space in repository
'primary' (…): … B free, … B reserved for running/queued backups, must keep
10% (…) free`. Each backup reserves its estimated size, and
`backup.min_free_percent` (default 10) must stay free after all of them.

**Days until full** on the **Dashboard** and **Metrics** pages shows the
soonest repository to fill (Prometheus:
`nc_backup_repository_days_until_full`, per repository).

To free space:

```bash
sudo docker exec nc-backup-api nbctl storage               # usage
sudo docker exec nc-backup-api nbctl cleanup               # what retention would delete
sudo docker exec nc-backup-api nbctl cleanup --force       # delete it
sudo docker exec nc-backup-api nbctl orphans list          # backups of removed VMs
sudo docker exec nc-backup-api nbctl orphans prune <uuid> --force
```

Retention runs after every successful backup and never deletes a VM's newest
restorable chain; orphans are never pruned by it. Shorten `retention` where
it keeps too much.

To add storage, bind-mount the disk into the API container in
`compose.override.yaml`, run `sudo make up`, then add a repository with that
container path on the **Repositories** page and assign VMs to it (or make it
the default). See [Repositories](configuration.md#repositories).

## OIDC sign-in

Gateway messages are in `sudo make logs SERVICE=nc-backup-gateway`. After a
config change, `sudo docker restart nc-backup-gateway`. See [OIDC
sign-in](web-ui.md#oidc-sign-in).

| You see | Cause and fix |
|---|---|
| `identity provider misconfigured`; log: `IdP discovery reports issuer '…', configured '…'` | `issuer` must equal the `issuer` in `<issuer>/.well-known/openid-configuration` exactly, trailing slash included. |
| Log: `IdP discovery … is not https` | Every endpoint the provider advertises must be HTTPS. |
| The provider rejects the redirect URI | Register `{redirect_base}/auth/callback` exactly, e.g. `https://backup-ui.example.com:9443/auth/callback`. `redirect_base` is the URL users type. |
| `no role for your groups`; log: `no group mapped to a role` | None of the user's groups is in `group_roles`. Add the group, check `groups_claim` is in the ID token, or set `default_role`. |
| `The identity provider is unreachable` | The gateway cannot reach the issuer. Check `sudo docker exec nc-backup-gateway getent hosts idp.example.com` and 443/tcp. Use break-glass meanwhile. |
| Log at sign-in: `returned no refresh_token` | Add `offline_access` to `scopes` and allow offline access at the provider. The session ends when the access token expires. |
| Sessions end early; log: `ending session of '…': refresh returned no ID token` | The provider leaves the ID token out of refresh responses. Configure it to return one. |
| Log: `ending session of '…': refresh rejected: …` | The provider revoked the refresh token. The user signs in again. |

**Break-glass.** Users under `auth.local.users` can sign in with
**Break-glass login** on the sign-in page, also when the provider is down.
Keep one admin there.
