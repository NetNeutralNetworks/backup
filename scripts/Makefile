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
guests: libvirt ## qcow-off, qcow-on, qcow-twodisk and the lab-restore dir pool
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
ceph: ceph-guests ## Both of the below

.PHONY: ceph-cluster
ceph-cluster: libvirt ## Cluster, an RBD pool + cephx user for the lab and for CloudStack, libvirt secret
	@$(LAB) ceph_cluster

.PHONY: ceph-guests
ceph-guests: ceph-cluster ## rbd-off, rbd-on, rbd-twodisk: the same guests on RBD
	@$(LAB) ceph_guests

.PHONY: ceph-check
ceph-check: _root ## Cluster healthy, the lab user confined to its pools, the RBD guests running
	@$(LAB) ceph_check

.PHONY: ceph-teardown
ceph-teardown: _root ## Remove the RBD guests, their images and the libvirt secret (the cluster stays)
	@$(LAB) ceph_teardown

.PHONY: ceph-purge
ceph-purge: _root ## Remove the cluster with all its data: CONFIRM=yes
	@[ "$(CONFIRM)" = yes ] || { echo "This removes the Ceph cluster and every image in it. Add CONFIRM=yes."; exit 1; }
	@$(LAB) ceph_purge

## CloudStack (management server and database containers, a KVM host, a zone; root and docker)
#   CLOUDSTACK_PORT=8080          API on http://127.0.0.1:<port>/client/api, UI on …/client/
#   CLOUDSTACK_BIND=127.0.0.1     publish address (the login is a fresh install's admin / password)
#   CLOUDSTACK_IMAGE=<ref>        management server image (default: 4.23.0.0, pinned by digest)
#   CS_NET_IP=10.252.0.1          this machine on the management network (a /24, bridge cloudbr0;
#                                 the management server is .2, the guest hypervisor .10)
#   CS_HOST=local|guest           the KVM host: this machine (a throwaway one, as in CI) or the guest hypervisor

.PHONY: cloudstack
cloudstack: _root ## Management server and database on bridge cloudbr0, admin API keys made
	@$(LAB) cloudstack

.PHONY: cloudstack-agent
cloudstack-agent: _root ## The 4.23 KVM agent on this machine (refused where netfilter-persistent is installed)
	@$(LAB) cloudstack_agent

.PHONY: cloudstack-guest
cloudstack-guest: ceph-cluster cloudstack ## Guest hypervisor cs-kvm (Ubuntu on RBD, nested KVM) with the agent
	@$(LAB) cloudstack_guest

.PHONY: cloudstack-zone
cloudstack-zone: _root ## Zone (disabled), pod, cluster, the KVM host (CS_HOST) Up, primary storage on Ceph Up
	@$(LAB) cloudstack_zone

.PHONY: cloudstack-vm
cloudstack-vm: _root ## A running CloudStack VM (CirrOS, Ceph, L2 network); nc-backup trusted on its KVM host
	@$(LAB) cloudstack_vm

.PHONY: cloudstack-qcow
cloudstack-qcow: _root ## The same VM on NFS (exported by the KVM host) and on local primary storage
	@$(LAB) cloudstack_qcow

.PHONY: cloudstack-tls
cloudstack-tls: _root ## libvirt TLS listener on the KVM host; nc-backup's certificate from CloudStack's CA
	@$(LAB) cloudstack_tls

.PHONY: cloudstack-env
cloudstack-env: ## Print CLOUDSTACK_URL / _API_KEY / _SECRET_KEY (for eval, or GITHUB_ENV in CI)
	@$(LAB) cloudstack_env

.PHONY: cloudstack-check
cloudstack-check: ## A signed API call with those keys is answered, an unsigned one refused
	@$(LAB) cloudstack_check

.PHONY: cloudstack-down
cloudstack-down: _root ## Remove the containers, their network and the guest hypervisor, with their data
	@$(LAB) cloudstack_down
