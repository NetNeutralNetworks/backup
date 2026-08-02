# nc-backup service image: the control-plane API + gateway, with
# virtnbdbackup/virtnbdrestore baked in so no separate runner image is needed.
#
#   docker build -t nc-backup .
#   docker run ... nc-backup           # API + gateway
#   docker run ... nc-backup api       # API only
#   docker run ... nc-backup gateway   # gateway only
#
# virtnbdbackup is installed from the project's own pinned .deb release (the
# Ubuntu archive lags and misses --ssh-private-key, added in 2.47 — which
# nc-backup needs for the qemu+ssh data path). apt installs the .deb so its
# compiled deps (python3-libnbd/-libvirt) resolve from the archive. It runs on
# the system Python; nc-backup only shells out to it, so the service lives in
# its own isolated venv, built in a separate stage and copied over.

########################################################################
# Builder: install nc-backup into a venv, copied wholesale below.
########################################################################
FROM ubuntu:26.04 AS builder

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3-venv \
    && rm -rf /var/lib/apt/lists/*

RUN python3 -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Pinned virtnbdbackup release (must be >= 2.47 for --ssh-private-key). Override
# at build time: --build-arg VIRTNBDBACKUP_VERSION=2.48
ARG VIRTNBDBACKUP_VERSION=2.47
ADD https://github.com/abbbi/virtnbdbackup/releases/download/v${VIRTNBDBACKUP_VERSION}/virtnbdbackup_${VIRTNBDBACKUP_VERSION}-1_all.deb /build/virtnbdbackup.deb


# The service, API client CLI and gateway (pure-wheel install, no toolchain).
COPY pyproject.toml README.md /build/
COPY src /build/src
RUN pip install --no-cache-dir /build

########################################################################
# Downloader: download virtnbdbackup below.
########################################################################
FROM ubuntu:26.04 AS downloader

# Pinned virtnbdbackup release (must be >= 2.47 for --ssh-private-key). Override
# at build time: --build-arg VIRTNBDBACKUP_VERSION=2.48
ARG VIRTNBDBACKUP_VERSION=2.48
ADD https://github.com/abbbi/virtnbdbackup/releases/download/v${VIRTNBDBACKUP_VERSION}/virtnbdbackup_${VIRTNBDBACKUP_VERSION}-1_all.deb /downloads/virtnbdbackup.deb


########################################################################
# Runtime
########################################################################
FROM ubuntu:26.04

RUN --mount=type=bind,from=downloader,source=/downloads,target=/downloads apt-get update \
    && apt-get install -y --no-install-recommends \
        # backup/restore runner — the pinned .deb; apt resolves its compiled
        # deps (python3-libnbd, python3-libvirt, ...) from the archive.
        /downloads/virtnbdbackup.deb \
        # virsh — discovery + recovery (config: runner.virsh_command)
        libvirt-clients \
        # qemu-img/qemu-nbd for restores; qemu-nbd also disconnects mount devices
        qemu-utils \
        # virtnbdmap's NBD backend + lsblk/mount for read-only file-restore mounts
        # (needs CAP_SYS_ADMIN + /dev/nbd* + host `modprobe nbd max_part=16` — see
        # docker-compose.yml). util-linux (lsblk/mount) is already in the base.
        nbdkit \
        # common guest filesystems the mount path must recognise
        ntfs-3g \
        # qemu+ssh:// transport to the hypervisors
        openssh-client \
        ca-certificates \
        # init/PID 1 that reaps orphaned ssh/virtnbdbackup grandchildren
        tini \
    && rm -rf /var/lib/apt/lists/* /tmp/virtnbdbackup.deb

COPY --from=builder /opt/venv /opt/venv
COPY deploy/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1

# Config + bootstrapped TLS PKI; operational state (SQLite job/audit history +
# metrics DBs, API only); backup storage; SSH keys/known_hosts for the default
# qemu+ssh://root@{fqdn}/system URIs.
VOLUME ["/etc/ncubed/nc-backup", "/var/lib/nc-backup", "/mnt/backup"]

# API (mTLS HTTPS) and gateway. NOTE: both bind localhost by default — set
# `backup_server.api.host: "::"` in the API config and `gateway.host: "::"` in
# the gateway config (or run with --network host) to reach them from outside.
EXPOSE 8443 9443

ENTRYPOINT ["/usr/bin/tini", "--", "docker-entrypoint.sh"]
CMD ["both"]
