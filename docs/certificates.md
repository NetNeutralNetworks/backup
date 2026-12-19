# Certificates

nc-backup has two certificate sets, each with its own CA:

| Set | Files | Used for |
|---|---|---|
| **Server certificate** | `<root>/tls/server.pem`, `server.key`, `cacert.pem` | HTTPS on both listeners: the API (8443) and the web UI (9443) |
| **Client PKI** | `<root>/api/pki/` | Who may call the API: the admin, the gateway and Prometheus |

![The server CA signs the HTTPS certificate; the client CA signs the admin, gateway and metrics certificates](images/certificates.svg)

`<root>` is `/etc/ncubed/nc-backup`; in Docker that is `../volumes` on the
host (`../volumes/tls`, `../volumes/api/pki`). On one host, the API and the
web UI share one server certificate.

## Generating them

The containers generate both sets on first start, with these commands:

```bash
nbctl tls init      # the server certificate and its CA
nbctl pki init      # the client CA and the three client certificates
```

Both keep what exists and never overwrite. The services refuse to start
without their certificates.

The CA keys are never written to disk: each CA signs its certificates and is
discarded. There is no renewal; a certificate is replaced by issuing a new set
under a new CA. Certificates last 10 years by default.

## The server certificate

`tls init` puts these names in it:

- the names in `tls.server_names` of both config files (`make install` writes
  `FQDN` there, plus `nc-backup-api` with the API role);
- names passed with `--name` (repeatable; the first becomes the CN);
- the host name, and `localhost`, `127.0.0.1` and `::1`.

### Trusting it in browsers

Import `<root>/tls/cacert.pem` (the CA, not `server.pem`) as a trusted root:

- **Windows:** `certmgr.msc` → Trusted Root Certification Authorities, or
  through group policy.
- **macOS:** Keychain Access → System → import, then set it to Always Trust.
- **Linux:** copy it to `/usr/local/share/ca-certificates/nc-backup.crt` and
  run `update-ca-certificates`.
- **Firefox** keeps its own store: Settings → Certificates → Authorities.

Each `tls init --force` creates a new CA, which browsers must trust again.

`tls init --days N` sets a shorter lifetime. Some browsers refuse server
certificates valid for more than 398 days, even under an imported root; for
those, issue the gateway's certificate with `--days 397` and replace it
yearly.

### Your own certificate

To use a certificate from your own CA, place these files at the fixed paths
before the first start: `server.pem` (the certificate, then any
intermediates), `server.key`, and `cacert.pem` (the CA chain that signed it).
`tls init` keeps a complete set, so the containers leave them alone. The
certificate must carry every name clients use; see
[Networking and DNS](networking.md#names).

A TLS-terminating proxy in front of the web UI also works. It must forward to
`https://<host>:9443` (the gateway always serves HTTPS) and pass the `Host`
header through unchanged: the gateway refuses changes whose `Origin` does not
match it.

## The client PKI

`pki init` creates a client CA and three client certificates. The API
accepts these and nothing else; each certificate's role is fixed:

| Certificate | Files in `<root>/api/pki/` | Role |
|---|---|---|
| admin | `admin.pem`, `admin.key` | Full access. Used by `nbctl` on the server. |
| gateway | `gateway.pem`, `gateway.key` | The web UI. Acts with the role of the signed-in user. |
| metrics | `nc-backup-metrics.pem`, `nc-backup-metrics.key` | Prometheus. Reads metrics only. |

Keys are mode `0600`. Keep the admin key on the server; `make backup` copies
it into its archive, so protect those archives too.

A gateway gets the gateway certificate through enrollment, together with the
API's server CA. It never sees the admin certificate.

### `nbctl` from another host

On the backup server itself, `nbctl` finds the admin certificate and
connects to `https://localhost:8443`. From elsewhere, copy the admin
certificate, its key and the server CA, then:

```bash
nbctl --url https://backup1.example.com:8443 \
  --cert admin.pem --key admin.key --cacert cacert.pem status
```

## Changing names

To add or change a name in the server certificate, for example a new FQDN or
an address the gateway connects to:

1. Edit `tls.server_names` in the config files on that host:
   `../volumes/api/config.yaml` and `../volumes/gateway/config.yaml` in Docker
   (both on a single host).
2. On a host with the API, check that no job runs: the restart below ends
   them. From the repository:

   ```bash
   sudo docker exec -i nc-backup-api python3 - < deploy/active_jobs.py
   ```

3. Reissue the certificate, which creates a new server CA, and restart. Use
   `docker restart`: `make restart` checks for jobs through the API, and the
   running API still presents the old certificate.

   **Single host:** reissue, restart the API, re-enroll the local server
   (its enrollment holds the old CA), then restart the gateway:

   ```bash
   sudo docker exec nc-backup-api nbctl tls init --force
   sudo docker restart nc-backup-api
   sudo docker exec nc-backup-api sh -c 'nbctl gateway servers rm local &&
     nbctl pki export-gateway --url https://nc-backup-api:8443 --id local --stdout |
     nbctl gateway servers add -'
   sudo docker restart nc-backup-gateway
   ```

   **Backup server:** reissue and restart, then re-enroll it in every gateway:

   ```bash
   sudo docker exec nc-backup-api nbctl tls init --force
   sudo docker restart nc-backup-api
   ```

   On each gateway host (`nbctl -t gateway servers list` shows the ids):

   ```bash
   sudo docker exec nc-backup-gateway nbctl gateway servers rm backup1.example.com
   ssh backup1.example.com docker exec nc-backup-api nbctl pki export-gateway --stdout \
     | sudo docker exec -i nc-backup-gateway nbctl gateway servers add - --verify
   sudo make restart
   ```

   An admin can instead edit the server on the web UI's **Backup servers**
   page and paste the fresh export.

   **Gateway host:**

   ```bash
   sudo docker exec nc-backup-gateway nbctl tls init --force
   sudo make restart
   ```

4. Trust the new `cacert.pem` in browsers, if the host serves the web UI.
   Prometheus and remote `nbctl` keep their client certificates but need the
   new `cacert.pem` too.

## Expiry and replacing the client PKI

Nothing renews a certificate. Check when they end:

```bash
sudo openssl x509 -noout -enddate -in ../volumes/tls/server.pem
sudo openssl x509 -noout -enddate -in ../volumes/api/pki/admin.pem
```

Replace the server certificate as in [Changing names](#changing-names), from
step 2.

The client PKI is replaced whole, also to revoke a leaked client key: its CA
key no longer exists, so no single certificate can be reissued.

1. `sudo make backup`.
2. Check that no job runs: the restart in step 3 ends them. Run this from the
   repository; it prints the active jobs and fails if there are any:

   ```bash
   sudo docker exec -i nc-backup-api python3 - < deploy/active_jobs.py
   ```

3. Move the old set away, create a new one and restart the API. Restart it
   with `docker restart`: `make restart` would check for jobs with the new
   admin certificate, which the running API does not accept yet.

   ```bash
   sudo mv ../volumes/api/pki ../volumes/api/pki.old
   sudo docker exec nc-backup-api nbctl pki init
   sudo docker restart nc-backup-api
   ```

4. Re-enroll the server in every gateway: the gateway's old client
   certificate is refused now. On a single host:

   ```bash
   sudo docker exec nc-backup-api sh -c 'nbctl gateway servers rm local &&
     nbctl pki export-gateway --url https://nc-backup-api:8443 --id local --stdout |
     nbctl gateway servers add -'
   sudo docker restart nc-backup-gateway
   ```

   For a separate backup server, run the gateway-host commands of step 3 in
   [Changing names](#changing-names) on each gateway.
5. Copy the new `nc-backup-metrics.pem` and `nc-backup-metrics.key` to
   Prometheus, and the new `admin.pem` and `admin.key` to hosts that run
   `nbctl` remotely.
6. Delete `../volumes/api/pki.old`: it holds the old private keys.
