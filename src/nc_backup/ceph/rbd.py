"""Ceph RBD command construction and output parsing.

Pure, like `jobs/engine.py`: builds the `rbd` argv that runs on a hypervisor and
parses its JSON output. Every name that ends up in a command is validated at
construction (fail closed), so a crafted domain XML can't smuggle an option.
"""

from __future__ import annotations

import json
import re
import shlex
import uuid as uuidlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

# Snapshots this service creates. Nothing outside this prefix is ever removed.
SNAP_PREFIX = "ncbackup-"
# Restore-point token in chain file names: `<dev>.inc.ncbackup.<N>.data`.
POINT_NAME = "ncbackup"
# A differential is named after the point it adds to and when it was taken:
# `<dev>.diff.ncbackup.<N>-<timestamp>.data`. Not a number, so not a point.
_DIFF_FILE_RE = re.compile(rf"\.diff\.{POINT_NAME}\.(\d+-\d+)\.data$")
# Images a restore creates carry this in their name. No other image is removed.
RESTORE_TAG = "-restored-"
# The image features `rbd create` is given. The others follow from an option
# (striping, data-pool) or are state of the image.
_CREATE_FEATURES = (
    "layering",
    "exclusive-lock",
    "object-map",
    "fast-diff",
    "deep-flatten",
    "journaling",
)

# A pool, namespace, image, snapshot or cephx user name: no leading '-' (would
# parse as an option) or '.', no separators ('/', '@') or shell metacharacters.
_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")
# A monitor address: hostname, IPv4 or bracketed IPv6, with an optional port.
_MON_RE = re.compile(r"^(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9][A-Za-z0-9.-]*)(:\d{1,5})?$")

# Runs `rbd` on the hypervisor. $1 monitors, $2 cephx user, $3 libvirt secret
# UUID, then the rbd arguments. An empty $3 uses the host's own /etc/ceph.
# Otherwise the key is read from libvirt into a 0600 file on tmpfs, so it never
# leaves the host and never appears on a command line.
HOST_SCRIPT = """\
set -eu
umask 077
command -v rbd >/dev/null 2>&1 || {
    echo 'nc-backup: rbd not found on this host (install ceph-common)' >&2
    exit 127
}
mons=$1 user=$2 secret=$3
shift 3
[ -n "$secret" ] || exec rbd "$@"
[ -z "$mons" ] || set -- -m "$mons" "$@"
# No ceph.conf to read: say so, or rbd complains on every call.
[ -e /etc/ceph/ceph.conf ] || set -- --no-config-file "$@"
# Key files a killed run left behind.
find /run -maxdepth 1 -name 'nc-backup-ceph.*' -mmin +1440 -delete 2>/dev/null || :
keyfile=$(mktemp /run/nc-backup-ceph.XXXXXX)
trap 'rm -f "$keyfile"' EXIT
trap 'exit 143' HUP INT TERM
virsh -c qemu:///system secret-get-value "$secret" >"$keyfile" </dev/null
rbd --id "$user" --keyfile "$keyfile" "$@"
"""


class InvalidName(ValueError):
    """A Ceph name or address that is not safe to put in a command."""


def _checked(kind: str, value: str) -> str:
    if not _NAME_RE.match(value):
        raise InvalidName(f"invalid {kind} name {value!r}")
    return value


@dataclass(frozen=True)
class CephAuth:
    """How the hypervisor authenticates to Ceph for one disk."""

    mons: tuple[str, ...]  # host[:port]; empty → the host's ceph.conf
    user: str  # cephx user, without the "client." prefix
    secret: str  # UUID of the libvirt secret holding the key

    def __post_init__(self) -> None:
        for mon in self.mons:
            if not _MON_RE.match(mon):
                raise InvalidName(f"invalid monitor address {mon!r}")
        _checked("cephx user", self.user)
        try:
            canonical = str(uuidlib.UUID(self.secret))
        except ValueError:
            raise InvalidName(f"invalid secret uuid {self.secret!r}") from None
        object.__setattr__(self, "secret", canonical)


@dataclass(frozen=True)
class Image:
    pool: str
    name: str
    namespace: str | None = None
    auth: CephAuth | None = None  # None → the host's own /etc/ceph

    def __post_init__(self) -> None:
        _checked("pool", self.pool)
        _checked("image", self.name)
        if self.namespace is not None:
            _checked("namespace", self.namespace)

    @classmethod
    def parse(cls, spec: str, auth: CephAuth | None = None) -> Image:
        """From a libvirt source name: `pool/image` or `pool/namespace/image`."""
        parts = spec.split("/")
        if len(parts) == 2:
            return cls(parts[0], parts[1], None, auth)
        if len(parts) == 3:
            return cls(parts[0], parts[2], parts[1], auth)
        raise InvalidName(f"invalid image spec {spec!r}")

    @property
    def spec(self) -> str:
        middle = f"{self.namespace}/" if self.namespace else ""
        return f"{self.pool}/{middle}{self.name}"


def snap_name(chain: str, ident: int | str) -> str:
    """The snapshot behind backup `ident` of chain folder `chain`: a restore
    point's number, or a differential's `<point>-<timestamp>`."""
    return _checked("snapshot", f"{SNAP_PREFIX}{chain}-{ident}")


def data_file(dev: str, level: str, ident: int | str) -> str:
    """Chain file holding disk `dev` as of backup `ident` (the catalog's `.data`
    naming; a full or copy carries no ident)."""
    _checked("disk", dev)
    if level in ("full", "copy"):
        return f"{dev}.{level}.data"
    return f"{dev}.{level}.{POINT_NAME}.{ident}.data"


def diff_ident(file_name: str) -> str | None:
    """The ident of a differential's chain file; None for any other file."""
    m = _DIFF_FILE_RE.search(file_name)
    return m.group(1) if m else None


def config_file(ident: int | str) -> str:
    """Chain file holding the domain XML saved with backup `ident`."""
    return f"vmconfig.{POINT_NAME}.{ident}.xml"


def _own_snap(snap: str) -> str:
    if not snap.startswith(SNAP_PREFIX):
        raise InvalidName(f"not an nc-backup snapshot: {snap!r}")
    return _checked("snapshot", snap)


def snap_create(image: Image, snap: str) -> list[str]:
    return ["snap", "create", "--no-progress", f"{image.spec}@{_own_snap(snap)}"]


def snap_rm(image: Image, snap: str) -> list[str]:
    return ["snap", "rm", "--no-progress", f"{image.spec}@{_own_snap(snap)}"]


def snap_ls(image: Image) -> list[str]:
    return ["snap", "ls", "--format", "json", image.spec]


def export_diff(image: Image, snap: str, from_snap: str | None = None) -> list[str]:
    """Write the diff up to `snap` to stdout: since `from_snap`, else since the
    image was created (a full)."""
    args = ["export-diff"]
    if from_snap is not None:
        args += ["--from-snap", _own_snap(from_snap)]
    return [*args, f"{image.spec}@{_own_snap(snap)}", "-"]


def diff(image: Image, from_snap: str) -> list[str]:
    """Extents changed on the live image since `from_snap`."""
    return ["diff", "--from-snap", _own_snap(from_snap), "--format", "json", image.spec]


def du(image: Image) -> list[str]:
    return ["du", "--format", "json", image.spec]


def info(image: Image) -> list[str]:
    return ["info", "--format", "json", image.spec]


def pool_stats(pool: str) -> list[str]:
    """Fails unless `pool` exists and the client may use it for images."""
    return ["pool", "stats", _checked("pool", pool)]


def restore_target(source: Image, stamp: str, pool: str | None = None) -> Image:
    """The new image a restore of `source` writes: in the same pool, or `pool`."""
    same_pool = pool is None or pool == source.pool
    return Image(
        pool or source.pool,
        f"{source.name}{RESTORE_TAG}{stamp}",
        source.namespace if same_pool else None,
        source.auth,
    )


def info_file(dev: str, ident: int | str) -> str:
    """Chain file holding the `rbd info` of disk `dev`'s image at backup `ident`."""
    return f"{dev}.{POINT_NAME}.{ident}.rbd.json"


def _count(what: str, value: object) -> str:
    if type(value) is not int or value <= 0:
        raise ValueError(f"invalid {what} {value!r}")
    return str(value)


def create_options(info: dict[str, Any], *, data_pool: bool) -> list[str]:
    """The `rbd create` options that build an image like the one `info` (its
    `rbd info`) describes; its data pool only with `data_pool`. Raises
    ValueError for a value that is not safe to put in a command."""
    if not isinstance(info, dict):
        raise ValueError("not the output of rbd info")
    args: list[str] = []
    if "object_size" in info:
        args += ["--object-size", _count("object size", info["object_size"])]
    saved = info.get("features", [])
    if not isinstance(saved, list):
        raise ValueError(f"invalid image features {saved!r}")
    if features := [f for f in _CREATE_FEATURES if f in saved]:
        args += ["--image-feature", ",".join(features)]
    if "striping" in saved:
        args += ["--stripe-unit", _count("stripe unit", info.get("stripe_unit"))]
        args += ["--stripe-count", _count("stripe count", info.get("stripe_count"))]
    if data_pool and info.get("data_pool") is not None:
        args += ["--data-pool", _checked("data pool", str(info["data_pool"]))]
    return args


def create(image: Image, options: Sequence[str] = ()) -> list[str]:
    """A new, empty image (import-diff sizes it), built with `options` (see
    `create_options`). Fails when the name is taken."""
    return ["create", "--size", "1", *options, image.spec]


def import_diff(image: Image) -> list[str]:
    """Apply one diff file, read from stdin, to the image. Zero runs are found
    in 64 KiB blocks, not rbd's default 4 KiB: every zero block found splits
    a write into smaller Ceph operations, which made restores ~3.5x slower;
    zero runs shorter than that are written as data."""
    return ["import-diff", "--sparse-size", "64K", "-", image.spec]


def remove(image: Image) -> list[str]:
    if RESTORE_TAG not in image.name:
        raise InvalidName(f"not a restored image: {image.spec!r}")
    return ["rm", "--no-progress", image.spec]


def host_argv(image: Image, args: list[str]) -> list[str]:
    """The argv that runs `rbd <args>` on the hypervisor (see HOST_SCRIPT)."""
    auth = image.auth
    credentials = (
        [",".join(auth.mons), auth.user, auth.secret] if auth else ["", "", ""]
    )
    return ["sh", "-c", HOST_SCRIPT, "sh", *credentials, *args]


def parallel_argv(commands: list[list[str]]) -> list[str]:
    """One argv that runs `commands` side by side: one hypervisor session for
    all. Prints `<index> <exit code>` per command, in order, on stdout, and
    each command's output on stderr, its lines prefixed `<index>: `."""
    lines = ["set -u", "d=$(mktemp -d)", "trap 'rm -rf \"$d\"' EXIT"]
    lines += [
        f'{shlex.join(c)} >"$d/{i}" 2>&1 & p{i}=$!' for i, c in enumerate(commands)
    ]
    lines += [
        f'wait "$p{i}"; echo "{i} $?"; sed "s/^/{i}: /" "$d/{i}" >&2'
        for i in range(len(commands))
    ]
    return ["sh", "-c", "\n".join(lines)]


def parse_parallel(stdout: str, count: int) -> list[int | None]:
    """Exit codes from `parallel_argv`'s output; None where none was reported."""
    codes: list[int | None] = [None] * count
    for line in stdout.splitlines():
        index, _, code = line.partition(" ")
        if index.isdigit() and int(index) < count and code.isdigit():
            codes[int(index)] = int(code)
    return codes


# ---- output parsing (raise ValueError on anything unexpected) -----------------


def _json_list(stdout: str) -> list[dict]:
    data = json.loads(stdout)
    if not isinstance(data, list) or not all(isinstance(e, dict) for e in data):
        raise ValueError("expected a JSON list of objects")
    return data


def parse_snap_names(stdout: str) -> list[str]:
    """Snapshot names from `rbd snap ls --format json`."""
    return [str(e["name"]) for e in _json_list(stdout) if "name" in e]


def parse_diff_bytes(stdout: str) -> int:
    """Changed bytes from `rbd diff --format json` (zeroed extents carry no data)."""
    return sum(
        int(e["length"])
        for e in _json_list(stdout)
        if str(e.get("exists", "true")).lower() == "true"
    )


def parse_du_bytes(stdout: str) -> int:
    """Used bytes from `rbd du --format json`: the image head plus one entry per
    snapshot, each holding the data only it references."""
    data = json.loads(stdout)
    images = data.get("images") if isinstance(data, dict) else None
    if not isinstance(images, list) or not images:
        raise ValueError("expected a JSON object with images")
    return sum(int(image["used_size"]) for image in images)
