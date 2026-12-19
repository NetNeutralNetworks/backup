#!/usr/bin/env bash
# `make restore`: put back an archive from `make backup`, optionally on another
# version of the checkout. Env: VOLUMES, ARCHIVE, ROLE, COMPOSE, MAIN_SERVICE, REF.
# The current state is moved aside first; any failure stops the restore.
set -euo pipefail

main() {
  local keep top trees d x need
  list=$(mktemp)
  trap 'rm -f "$list"' EXIT

  # Validate the archive before touching anything: only plain files and
  # folders, in the trees `make backup` writes, with what this role needs.
  # Another role's trees, which older archives hold, are not restored.
  case "$ROLE" in
    api) trees="tls api state-api" ;;
    gateway) trees="tls gateway state-gateway" ;;
    all) trees="tls api gateway state-api state-gateway" ;;
    *) die "unknown role: ${ROLE:-none}" ;;
  esac
  x=$(tar -tvzf "$ARCHIVE" | cut -c1 | sort -u) || die "cannot read $ARCHIVE"
  [ -z "$(tr -d -- '-d\n' <<<"$x")" ] || die "$ARCHIVE holds links or special files"
  tar -tzf "$ARCHIVE" >"$list" || die "cannot read $ARCHIVE"
  while IFS= read -r x; do
    case "$x" in /* | ../* | */../* | */..) die "unsafe path in the archive: $x" ;; esac
    case "${x%%/*}" in tls | api | gateway | state-api | state-gateway) ;; *) die "unexpected entry in the archive: $x" ;; esac
    case " $trees " in *" ${x%%/*} "*) ;; *) continue ;; esac
    case "$x" in state-*)
      case "${x#*/}" in */*/*) die "unexpected entry in the archive: $x" ;; "" | snapshot/ | snapshot/*.db) ;;
        *) die "unexpected entry in the archive: $x" ;; esac ;;
    esac
  done <"$list"
  need="tls/server.pem tls/server.key tls/cacert.pem"
  case "$ROLE" in api | all)
    need+=" api/config.yaml state-api/snapshot/history.db api/pki/cacert.pem"
    for x in admin gateway nc-backup-metrics; do need+=" api/pki/$x.pem api/pki/$x.key"; done ;;
  esac
  case "$ROLE" in gateway | all) need+=" gateway/config.yaml state-gateway/snapshot/gateway.db" ;; esac
  for x in $need; do
    grep -qxF "$x" "$list" || die "$ARCHIVE is not a backup of this $ROLE host: no $x"
  done
  top=""
  for d in $trees; do
    if grep -q "^$d/" "$list"; then top+=" $d"; fi
  done

  if [ -n "${REF:-}" ]; then
    git diff --quiet && git diff --cached --quiet || die "uncommitted changes in the tree: commit or stash them first"
    git rev-parse --verify --quiet "$REF^{commit}" >/dev/null || die "no such version: $REF"
    git checkout --detach "$REF"
  fi

  $COMPOSE stop

  # Move what the archive replaces aside, so nothing newer than it survives.
  keep="$VOLUMES/pre-restore-$(date +%Y%m%d-%H%M%S)"
  echo "Moving the current state to $keep."
  install -d -m 700 "$keep"
  # Leftover snapshots: only the archive's may become the live databases.
  for d in state-api state-gateway; do
    if [ -e "$VOLUMES/$d/snapshot" ]; then
      install -d -m 700 "$keep/$d"
      mv "$VOLUMES/$d/snapshot" "$keep/$d/"
    fi
  done
  for d in $top; do
    case "$d" in
      tls | api | gateway)
        if [ -e "$VOLUMES/$d" ]; then mv "$VOLUMES/$d" "$keep/"; fi ;;
      state-api | state-gateway)
        install -d -m 700 "$keep/$d"
        for x in "$VOLUMES/$d"/*.db "$VOLUMES/$d"/*.db-wal "$VOLUMES/$d"/*.db-shm; do
          if [ -e "$x" ]; then mv "$x" "$keep/$d/"; fi
        done ;;
    esac
  done

  # shellcheck disable=SC2086 # one tree per word
  tar -C "$VOLUMES" -xzf "$ARCHIVE" $top
  for d in $top; do
    case "$d" in state-api | state-gateway)
      for x in "$VOLUMES/$d/snapshot"/*.db; do
        if [ -e "$x" ]; then mv "$x" "$VOLUMES/$d/"; fi
      done
      rmdir "$VOLUMES/$d/snapshot" ;;
    esac
  done

  # This checkout's image: a rollback must not start the newer one.
  $COMPOSE build "$MAIN_SERVICE"
  $COMPOSE up -d --wait
}

die() {
  echo "restore: $*" >&2
  exit 1
}

# Parsed whole before it runs: the checkout above may replace this file.
main "$@"
exit
