# nc-backup — install and day-to-day management.   `make` (or `make help`) lists the targets.
#
# Layout as the other ncubed servers: this repo is /opt/ncubed/servers/nc-backup/app,
# with ../env/.env (make's settings) and ../volumes (configs, PKI, state, backups)
# next to it. One setting, given once and remembered in ../env/.env (asked when
# missing):
#   ROLE=api|gateway|all   the services to run: the backup API, the gateway, or both
# Runs plain `docker compose`, so a local compose.override.yaml (untracked) is
# picked up for site specifics: Traefik labels, host networking, …
# Run as root (sudo make …): install changes the host, and docker needs root.

SHELL := /bin/bash
.DEFAULT_GOAL := help

ENV_FILE ?= ../env/.env
VOLUMES := ../volumes
BACKUP_DIR := $(VOLUMES)/backups
ROLES := api gateway all

# ROLE given for this run: on the command line, or exported in the shell (only
# when valid there).
GIVEN_ROLE := $(if $(filter command line,$(origin ROLE)),$(ROLE),$(if $(filter environment environment override,$(origin ROLE)),$(filter $(ROLES),$(ROLE))))
ifneq ($(filter-out $(ROLES),$(GIVEN_ROLE)),)
$(error ROLE must be one of: $(ROLES))
endif

# Recursively expanded on purpose: read after _env has saved (or asked for) it.
# Only a valid value counts; anything else is asked again.
SAVED_ROLE = $(filter $(ROLES),$(shell sed -n 's/^NC_BACKUP_ROLE=//p' $(ENV_FILE) 2>/dev/null | tail -n1 | tr -d "\"' "))
ROLE_NOW = $(or $(GIVEN_ROLE),$(SAVED_ROLE))
HAS_API = $(filter api all,$(ROLE_NOW))
HAS_GATEWAY = $(filter gateway all,$(ROLE_NOW))
COMPOSE = docker compose $(if $(HAS_API),--profile api) $(if $(HAS_GATEWAY),--profile gateway)
# Builds the image both services share (building it twice in parallel collides);
# the shell runs there: the API container, else the gateway's.
MAIN_SERVICE = $(if $(HAS_API),nc-backup-api,nc-backup-gateway)
# TEMPORARY, only while https://github.com/abbbi/virtnbdbackup/pull/326 is
# open: the image gets virtnbdbackup 2.55 with that pull request's virtnbdmap
# (incremental backups read in place, not replayed), built from this commit of
# our fork. Revert this once the pull request is merged or declined.
VIRTNBDBACKUP_FORK = --build-arg VIRTNBDBACKUP_REPO=NetNeutralNetworks/virtnbdbackup \
  --build-arg VIRTNBDBACKUP_REF=75ecd855f95bc650aa766836b9bf5be6e4b44459
SERVICE ?=

# ---------------------------------------------------------------- helpers

.PHONY: help
help: ## Show this help
	@awk 'BEGIN {FS = ":.*## "} \
	  /^## / {printf "\n\033[1m%s\033[0m\n", substr($$0, 4); next} \
	  /^[a-zA-Z0-9_-]+:.*## / {printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)
	@echo
	@echo "  Variables: ROLE=api|gateway|all (now: $(or $(ROLE_NOW),not set — asked on first use))"
	@echo

# Settles ROLE: one given for this run is saved in ../env/.env; with none given
# and none saved, ask (interactive) and save.
.PHONY: _env
_env:
	@want="$(GIVEN_ROLE)"; have="$(SAVED_ROLE)"; \
	install -d -m 700 "$$(dirname "$(ENV_FILE)")" && (umask 077; touch "$(ENV_FILE)"); \
	if [ -z "$$want" ] && [ -z "$$have" ]; then \
	  [ -t 0 ] || { echo "NC_BACKUP_ROLE is not set in $(ENV_FILE): run once with ROLE=api|gateway|all."; exit 1; }; \
	  until [[ " $(ROLES) " == *" $$want "* && -n $$want ]]; do \
	    read -rp "ROLE: the backup API, the gateway (web UI), or both (api, gateway, all): " want; \
	  done; \
	fi; \
	if [ -n "$$want" ] && [ "$$want" != "$$have" ]; then \
	  if grep -q '^NC_BACKUP_ROLE=' "$(ENV_FILE)"; then sed -i "s/^NC_BACKUP_ROLE=.*/NC_BACKUP_ROLE=$$want/" "$(ENV_FILE)"; \
	  else printf 'NC_BACKUP_ROLE=%s\n' "$$want" >> "$(ENV_FILE)"; fi; \
	  echo "ROLE=$$want saved in $(ENV_FILE)$${have:+ (was $$have)}"; \
	fi

# Without its config a service would start on defaults, unreachable or without users.
.PHONY: _configs
_configs:
	@for f in $(if $(HAS_API),$(VOLUMES)/api/config.yaml) $(if $(HAS_GATEWAY),$(VOLUMES)/gateway/config.yaml); do \
	  [ -f $$f ] || { echo "No $$f: install first (sudo make install)."; exit 1; }; done

# The data folders belong to root (the containers write them).
.PHONY: _root
_root:
	@[ "$$(id -u)" = 0 ] || { echo "Run as root: sudo make $(MAKECMDGOALS)"; exit 1; }

# ROLE=all: enroll the local API in the gateway as server `local`, while the
# gateway has no servers yet.
.PHONY: _enroll
_enroll:
	@if [ "$(ROLE_NOW)" = all ] && ! $(COMPOSE) exec -T nc-backup-api \
	    sh -c 'ls /etc/ncubed/nc-backup/gateway/mtls/*/client.pem' >/dev/null 2>&1; then \
	  $(COMPOSE) exec -T nc-backup-api sh -c "nbctl pki export-gateway --stdout \
	    --url https://nc-backup-api:8443 --id local --label $$(hostname -s) | nbctl gateway servers add -" && \
	  $(COMPOSE) restart nc-backup-gateway; fi

# A restart kills running backups, restores and file-restore mounts: refuse while
# the API has any (FORCE=1 skips the check).
.PHONY: _idle
_idle:
	@[ "$(FORCE)" = 1 ] || [ -z "$(HAS_API)" ] || \
	  ! $(COMPOSE) ps --status running --services | grep -qx nc-backup-api || \
	  $(COMPOSE) exec -T nc-backup-api python3 - < deploy/active_jobs.py || \
	  { echo "Not restarting: wait for the jobs to finish (docker exec nc-backup-api nbctl jobs list), or add FORCE=1."; exit 1; }

## Setup

.PHONY: install
install: _env ## First install on a new host: Docker, nbd, ../volumes, configs, start (asks questions)
	NC_BACKUP_ROLE=$(ROLE_NOW) VOLUMES=$(VOLUMES) FQDN=$(FQDN) bash deploy/first_setup.sh
	@$(MAKE) --no-print-directory up

## Stack (ROLE, saved in ../env/.env after the first use)

.PHONY: up
up: _env _configs ## Build and start, then wait until healthy
	$(COMPOSE) build $(VIRTNBDBACKUP_FORK) $(MAIN_SERVICE)
	$(COMPOSE) up -d --wait
	@$(MAKE) --no-print-directory _enroll ps

.PHONY: down
down: _env ## Stop and remove the containers (../volumes is kept)
	$(COMPOSE) down

.PHONY: stop
stop: _env ## Stop the containers without removing them
	$(COMPOSE) stop

.PHONY: restart
restart: _env _idle ## Restart the services (FORCE=1 also while jobs run)
	$(COMPOSE) restart

.PHONY: ps
ps: _env ## Show container status
	@$(COMPOSE) ps

.PHONY: logs
logs: _env ## Follow logs (all services, or SERVICE=nc-backup-api|nc-backup-gateway)
	$(COMPOSE) logs -f --tail=200 $(SERVICE)

.PHONY: shell
shell: _env ## Shell in a container (the API's by default, or SERVICE=…)
	$(COMPOSE) exec $(or $(SERVICE),$(MAIN_SERVICE)) bash

.PHONY: update
update: _env _configs ## git pull, build, restart when no job runs (FORCE=1 skips that check)
	@git diff --quiet && git diff --cached --quiet || \
	  { echo "Uncommitted changes in the tree: commit or stash them first."; exit 1; }
	git pull --ff-only
	$(COMPOSE) build --pull $(VIRTNBDBACKUP_FORK) $(MAIN_SERVICE)
	@$(MAKE) --no-print-directory _idle
	$(COMPOSE) up -d --wait
	@$(MAKE) --no-print-directory _enroll ps
	@echo "Updated to $$($(MAKE) --no-print-directory version)."

.PHONY: deploy
deploy: _env ## Back up, then update
	@$(MAKE) --no-print-directory backup
	@$(MAKE) --no-print-directory update

## State

.PHONY: backup
backup: _root _env _configs ## Copy configs, PKI and databases to ../volumes/backups/ (safe while running)
	@install -d -m 700 $(BACKUP_DIR)
	@$(if $(HAS_API),$(COMPOSE) run --rm --no-deps -T nc-backup-api python3 - < deploy/snapshot_state.py)
	@$(if $(HAS_GATEWAY),$(COMPOSE) run --rm --no-deps -T nc-backup-gateway python3 - < deploy/snapshot_state.py)
	@f=$(BACKUP_DIR)/nc-backup-$$(date +%Y%m%d-%H%M%S).tar.gz; umask 077; \
	dirs=$$(cd $(VOLUMES) && ls -d tls api gateway state-api/snapshot state-gateway/snapshot 2>/dev/null); \
	if tar -C $(VOLUMES) -czf $$f $$dirs; then \
	  echo "Backup: $$f ($$(du -h $$f | cut -f1)). It holds the private keys: keep it safe."; \
	else rm -f $$f; echo "Backup FAILED"; exit 1; fi; \
	rm -rf $(VOLUMES)/state-api/snapshot $(VOLUMES)/state-gateway/snapshot

.PHONY: restore
restore: _root _env ## Restore a backup: make restore FILE=<name in ../volumes/backups> CONFIRM=yes
	@[ -n "$(FILE)" ] || { echo "Usage: make restore FILE=<file in $(BACKUP_DIR)> CONFIRM=yes"; ls -1t $(BACKUP_DIR) 2>/dev/null | head; exit 1; }
	@[ "$(CONFIRM)" = yes ] || { echo "This replaces the configs, certificates and databases. Add CONFIRM=yes."; exit 1; }
	@[ -f "$(BACKUP_DIR)/$(notdir $(FILE))" ] || { echo "No such backup: $(BACKUP_DIR)/$(notdir $(FILE))"; exit 1; }
	$(COMPOSE) stop
	tar -C $(VOLUMES) -xzf $(BACKUP_DIR)/$(notdir $(FILE))
	@for s in state-api state-gateway; do d=$(VOLUMES)/$$s; [ -d $$d/snapshot ] || continue; \
	  rm -f $$d/*.db-wal $$d/*.db-shm && mv $$d/snapshot/*.db $$d/ && rmdir $$d/snapshot; done
	$(COMPOSE) up -d --wait

## Info

.PHONY: version
version: ## Show the version of this checkout
	@sed -n 's/^version = "\(.*\)"$$/\1/p' pyproject.toml
