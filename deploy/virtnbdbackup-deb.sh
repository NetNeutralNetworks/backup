#!/bin/sh
# Build virtnbdbackup's .deb from a commit of a fork, as root on Ubuntu:
#   virtnbdbackup-deb.sh <owner/repo> <commit> <out.deb>
# The image (Dockerfile) and the lab (scripts/lab.sh) both build with this. The
# package version ends in +g<commit>, so dpkg tells which build is installed.
set -eu
repo="$1" ref="$2" out="$3"
# a full commit hash: a branch or tag could move
echo "$ref" | grep -Eqx '[0-9a-f]{40}' || { echo "commit: 40 hex digits" >&2; exit 1; }
echo "$repo" | grep -Eqx '[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+' || { echo "repo: owner/name" >&2; exit 1; }
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends ca-certificates curl \
    build-essential debhelper dh-python fakeroot python3-all python3-setuptools python3-stdeb \
    python3-libnbd python3-libvirt python3-lxml python3-paramiko python3-colorlog
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
curl -fsSL "https://github.com/${repo}/archive/${ref}.tar.gz" | tar -xz -C "$tmp"
cd "${tmp}/virtnbdbackup-${ref}"
# its setup.py names no maintainer, which dpkg requires; its test discovery
# imports the runtime dependencies, which are not all here
DEB_BUILD_OPTIONS=nocheck python3 setup.py --command-packages=stdeb.command \
    sdist_dsc --maintainer "nc-backup build <root@localhost>" \
    --debian-version "1+g$(echo "$ref" | cut -c1-12)" bdist_deb
cp deb_dist/virtnbdbackup_*_all.deb "$out"
