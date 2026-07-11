# nc-backup service image: the control-plane API + management UI, with
# virtnbdbackup/virtnbdrestore baked in so no separate runner image is needed.
#
#   docker build -t nc-backup .
#   docker run ... nc-backup           # API + UI
#   docker run ... nc-backup api       # API only
#   docker run ... nc-backup ui        # UI only
#
# virtnbdbackup comes from the Ubuntu archive (README requires >= 2.30) and
# runs on the system Python with its apt-managed dependencies; nc-backup only
# shells out to it, so the service lives in its own isolated venv, built in a
# separate stage and copied over.

########################################################################
# Builder: install nc-backup into a venv, copied wholesale below.
########################################################################
FROM ubuntu:26.04 AS builder

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3-venv \
    && rm -rf /var/lib/apt/lists/*

RUN python3 -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# The service, API client CLI and web UI (pure-wheel install, no toolchain).
COPY pyproject.toml README.md /build/
COPY src /build/src
RUN pip install --no-cache-dir /build

########################################################################
# Runtime
########################################################################
FROM ubuntu:26.04

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        # backup/restore runner (pulls python3-libnbd, python3-libvirt, ...)
        virtnbdbackup \
        # virsh — discovery + recovery (config: runner.virsh_command)
        libvirt-clients \
        # qemu-img/qemu-nbd for restores
        qemu-utils \
        # qemu+ssh:// transport to the hypervisors
        openssh-client \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /opt/venv /opt/venv
COPY deploy/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1

# Config + bootstrapped TLS PKI; backup storage; SSH keys/known_hosts for the
# default qemu+ssh://root@{fqdn}/system URIs.
VOLUME ["/etc/ncubed/backup", "/mnt/backup", "/root/.ssh"]

# API (mTLS HTTPS) and web UI. NOTE: both bind localhost by default — set
# `backup_server.api.host: "::"` / `management.host: "::"` in config.yaml (or
# run the container with --network host) to reach them from outside.
EXPOSE 8443 9443

ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["both"]
