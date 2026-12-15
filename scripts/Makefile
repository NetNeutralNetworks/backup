# nc-backup lab: a libvirt/qemu hypervisor with guests to back up, a Ceph
# cluster and a CloudStack management server, each installed on its own.
# `make -C scripts` (or `make -C scripts help`) lists the targets.
#
# For a throwaway Ubuntu/Debian machine or a CI runner: the hypervisor and ceph
# targets install packages and change the host, so they run as root
# (sudo make -C scripts …). Every target is idempotent. The steps are in lab.sh.
#
# Settings are make variables, given on the command line (sudo drops the
# environment): sudo make -C scripts ceph CEPH_OSD_SIZE=2G

SHELL := /bin/bash
.DEFAULT_GOAL := help
.NOTPARALLEL:

LAB := ./lab.sh

.PHONY: help
help: ## Show this help
	@awk 'BEGIN {FS = ":.*## "} \
	  /^## / {printf "\n\033[1m%s\033[0m\n", substr($$0, 4); next} \
	  /^#   / {print substr($$0, 2); next} \
	  /^[a-zA-Z0-9_-]+:.*## / {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)
	@echo

.PHONY: _root
_root:
	@[ "$$(id -u)" = 0 ] || { echo "Run as root: sudo make -C scripts $(MAKECMDGOALS)"; exit 1; }

## Hypervisor
#   NC_BACKUP_ROOT=/etc/ncubed/nc-backup   the services' config tree
#   KEY="ssh-ed25519 …" | KEY_FILE=<path>  also authorize a remote nc-backup server's key for root
#   SUDOERS=0                              no passwordless-sudo drop-in
#   NCB_PY=<python>                        a python that imports nc_backup (default ../.venv)
#   DATA_FILL=16M                          random data per data disk (default: the whole disk)

.PHONY: hypervisor
hypervisor: guests ssh $(if $(filter 0,$(SUDOERS)),,sudoers) apparmor nbd config ## Everything below: a host nc-backup can back up
	@$(LAB) summary

.PHONY: packages
packages: _root ## libvirt, qemu, nbdkit, sshd and the pinned virtnbdbackup
	@$(LAB) packages

.PHONY: libvirt
libvirt: packages ## libvirtd running, default NAT network active
	@$(LAB) libvirt

.PHONY: guests
guests: libvirt ## Four CirrOS guests: shut off, two qcow2 disks, qcow2 + raw, manual
	@$(LAB) guests

.PHONY: ssh
ssh: packages ## Key-only root@localhost for qemu+ssh, host keys trusted, auth verified
	@$(LAB) ssh

.PHONY: sudoers
sudoers: packages ## Passwordless sudo on virsh/virtnbdbackup/virtnbdrestore for the invoking user
	@$(LAB) sudoers

.PHONY: apparmor
apparmor: _root ## Let the confined guest qemu create virtnbdbackup's sockets
	@$(LAB) apparmor

.PHONY: nbd
nbd: _root ## nbd kernel module with partitions, for file-restore mounts
	@$(LAB) nbd

.PHONY: config
config: _root ## Lab configs installed, server certificate and client PKI generated
	@$(LAB) config

.PHONY: teardown
teardown: _root ## Remove the guests, backup storage, certificates and host changes
	@$(LAB) teardown

.PHONY: recreate
recreate: teardown hypervisor ## teardown, then hypervisor

## Ceph (MicroCeph snap, single node)
#   CEPH_OSD_DISKS="/dev/vdb /dev/vdc /dev/vdd"   OSDs on these disks (WIPED) instead of loop files
#   CEPH_OSD_SIZE=4G  CEPH_OSD_COUNT=3            loop-file OSDs
#   CEPH_MON_IP=<ip>                              monitor address (default: the host's primary IP)

.PHONY: ceph
ceph: ceph-guest ## Both of the below

.PHONY: ceph-cluster
ceph-cluster: libvirt ## Cluster, an RBD pool + cephx user for the lab and for CloudStack, libvirt secret
	@$(LAB) ceph_cluster

.PHONY: ceph-guest
ceph-guest: ceph-cluster ## guest-rbd: a running guest with both disks on RBD
	@$(LAB) ceph_guest

.PHONY: ceph-check
ceph-check: _root ## Cluster healthy, the lab user confined to its pool, guest-rbd running
	@$(LAB) ceph_check

.PHONY: ceph-teardown
ceph-teardown: _root ## Remove guest-rbd, its images and the libvirt secret (the cluster stays)
	@$(LAB) ceph_teardown

.PHONY: ceph-purge
ceph-purge: _root ## Remove the cluster with all its data: CONFIRM=yes
	@[ "$(CONFIRM)" = yes ] || { echo "This removes the Ceph cluster and every image in it. Add CONFIRM=yes."; exit 1; }
	@$(LAB) ceph_purge

## CloudStack (management server + database containers; needs docker, not root)
#   CLOUDSTACK_PORT=8080          API on http://127.0.0.1:<port>/client/api, UI on …/client/
#   CLOUDSTACK_BIND=127.0.0.1     publish address (the login is a fresh install's admin / password)
#   CLOUDSTACK_IMAGE=<ref>        management server image (default: 4.22.1.0, pinned by digest)

.PHONY: cloudstack
cloudstack: ## Management server and database up, admin API keys made
	@$(LAB) cloudstack

.PHONY: cloudstack-env
cloudstack-env: ## Print CLOUDSTACK_URL / _API_KEY / _SECRET_KEY (for eval, or GITHUB_ENV in CI)
	@$(LAB) cloudstack_env

.PHONY: cloudstack-check
cloudstack-check: ## A signed API call with those keys is answered, an unsigned one refused
	@$(LAB) cloudstack_check

.PHONY: cloudstack-down
cloudstack-down: ## Remove both containers and their data
	@$(LAB) cloudstack_down
