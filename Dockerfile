# nc-backup service image: control-plane API + gateway, with
# virtnbdbackup/virtnbdrestore baked in so no separate runner image is needed.
#
#   docker build -t nc-backup .
#   docker run ... nc-backup           # API + gateway
#   docker run ... nc-backup api       # API only
#   docker run ... nc-backup gateway   # gateway only
#
# virtnbdbackup comes from its own pinned .deb, not the Ubuntu archive, which
# lags behind --ssh-private-key (2.47), qemu+tls (2.48), --json (2.53) and
# mapping compressed backups (2.54).
# Installed via apt so
# its compiled deps resolve from the archive. It runs on the system Python;
# nc-backup only shells out to it, so the service gets its own venv.

########################################################################
# Builder: install nc-backup into a venv, copied wholesale below.
########################################################################
FROM ubuntu:26.04 AS builder

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3-venv binutils \
    && rm -rf /var/lib/apt/lists/*

RUN python3 -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# The service, API client CLI and gateway (pure-wheel install, no toolchain).
# Dropping pip and stripping the wheels saves ~30MB; must happen here, since a
# later removal would not shrink the copied venv.
COPY pyproject.toml README.md /build/
COPY src /build/src
RUN pip install --no-cache-dir /build \
    && pip uninstall -y pip \
    && find /opt/venv -name '*.so' -exec strip --strip-unneeded {} +

########################################################################
# Downloader: download virtnbdbackup below.
########################################################################
FROM ubuntu:26.04 AS downloader

# Pinned release, must be >= 2.54. Override: --build-arg VIRTNBDBACKUP_VERSION=x
ARG VIRTNBDBACKUP_VERSION=2.55
ADD https://github.com/abbbi/virtnbdbackup/releases/download/v${VIRTNBDBACKUP_VERSION}/virtnbdbackup_${VIRTNBDBACKUP_VERSION}-1_all.deb /downloads/virtnbdbackup.deb

# TEMPORARY, only while https://github.com/abbbi/virtnbdbackup/pull/326 is
# open: the .deb is built from this commit of our fork instead (2.55 with the
# pull request's virtnbdmap: incremental backups read in place, not replayed).
# Both set empty: the release above. Empty them once the pull request is
# merged or declined.
ARG VIRTNBDBACKUP_REPO=NetNeutralNetworks/virtnbdbackup
ARG VIRTNBDBACKUP_REF=893ba3a53474dcaf7ec71fe5916174b385913596
RUN [ -z "${VIRTNBDBACKUP_REPO}${VIRTNBDBACKUP_REF}" ] || { \
        # a full commit hash: a branch or tag could move
        echo "$VIRTNBDBACKUP_REF" | grep -Eqx '[0-9a-f]{40}' \
        && echo "$VIRTNBDBACKUP_REPO" | grep -Eqx '[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+' \
        && apt-get update \
        && apt-get install -y --no-install-recommends ca-certificates curl \
            build-essential debhelper dh-python fakeroot python3-all python3-setuptools python3-stdeb \
            python3-libnbd python3-libvirt python3-lxml python3-paramiko python3-colorlog \
        && curl -fsSL "https://github.com/${VIRTNBDBACKUP_REPO}/archive/${VIRTNBDBACKUP_REF}.tar.gz" \
            | tar -xz -C /tmp \
        && cd "/tmp/virtnbdbackup-${VIRTNBDBACKUP_REF}" \
        # its setup.py names no maintainer, which dpkg requires; its test
        # discovery imports the runtime dependencies, which are not here
        && DEB_BUILD_OPTIONS=nocheck python3 setup.py --command-packages=stdeb.command \
            sdist_dsc --maintainer "nc-backup image build <root@localhost>" bdist_deb \
        && cp deb_dist/virtnbdbackup_*_all.deb /downloads/virtnbdbackup.deb; }


########################################################################
# Runtime
########################################################################
FROM ubuntu:26.04

RUN --mount=type=bind,from=downloader,source=/downloads,target=/downloads apt-get update \
    # the published base lags behind the archive's security updates
    && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends \
        # backup/restore runner; apt resolves its compiled deps from the archive
        /downloads/virtnbdbackup.deb \
        # virsh — discovery + recovery (config: runner.virsh_command)
        libvirt-clients \
        # qemu-img/qemu-nbd for restores; qemu-nbd also disconnects mount devices
        qemu-utils \
        # virtnbdmap's NBD backend for file-restore mounts (needs CAP_SYS_ADMIN,
        # /dev/nbd* and host `modprobe nbd max_part=16` — see compose.yaml);
        # lsblk/mount come from util-linux in the base
        nbdkit \
        # common guest filesystems the mount path must recognise
        ntfs-3g \
        # qemu+ssh:// transport to the hypervisors
        openssh-client \
        ca-certificates \
        # HTTPS/mTLS liveness probes (see the compose.yaml healthchecks)
        curl \
        # init/PID 1 that reaps orphaned ssh/virtnbdbackup grandchildren
        tini \
    # nbdkit-plugin-python hard-depends on python3-boto3, dragging in
    # python3-botocore (~108MB) for nbdkit's S3 plugin, which nothing here uses.
    # Safe in this final stage; a derived image running apt would refetch it.
    && dpkg --purge --force-depends python3-boto3 python3-botocore python3-s3transfer \
    && rm -rf /var/lib/apt/lists/* /tmp/virtnbdbackup.deb

COPY --from=builder /opt/venv /opt/venv
COPY deploy/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
# The venv last: nbdkit's embedded Python takes its prefix from the first
# python3 on PATH, and needs the system's (python3-lz4 for virtnbdmap).
ENV PATH="$PATH:/opt/venv/bin" \
    PYTHONUNBUFFERED=1

# libnbd, virtnbdbackup's NBD client, reads its TLS certificates (as root) only
# from /etc/pki/libnbd: there, the qemu+tls client certificate (`nbd_tls`).
RUN mkdir -p /etc/pki/libnbd \
    && ln -s /etc/ncubed/nc-backup/api/qemu-tls/cacert.pem /etc/pki/libnbd/ca-cert.pem \
    && ln -s /etc/ncubed/nc-backup/api/qemu-tls/clientcert.pem /etc/pki/libnbd/client-cert.pem \
    && ln -s /etc/ncubed/nc-backup/api/qemu-tls/clientkey.pem /etc/pki/libnbd/client-key.pem

# Config + TLS PKI + qemu+ssh keys; operational state (SQLite job/audit/metrics
# DBs, API only); backup storage.
VOLUME ["/etc/ncubed/nc-backup", "/var/lib/nc-backup", "/mnt/backup"]

# API (mTLS HTTPS) and gateway. Both bind localhost by default — set
# `backup_server.api.host` and `gateway.host` to "::" (or use --network host) to
# reach them from outside.
EXPOSE 8443 9443

ENTRYPOINT ["/usr/bin/tini", "--", "docker-entrypoint.sh"]
CMD ["both"]
