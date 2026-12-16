"""The small files a VM needs besides its disks: firmware, NVRAM, kernel,
initrd and the state of an emulated TPM. What is saved, and under which names,
follows virtnbdbackup, so a chain of either engine holds the same things.
Pure, like `ceph/rbd.py`."""

from __future__ import annotations

import posixpath
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from ..ceph.rbd import POINT_NAME

MAX_BYTES = 256 * 1024 * 1024
AUTOSTART = "autostart"
OSINFO = "osinfo"
BITLOCKER = "bitlocker.recovery.key"
TPM_PREFIX = "swtpm-"
# A saved definition is not trusted with paths: files are put back here only.
RESTORE_ROOT = "/var/lib/libvirt/"

_BOOT = ("loader", "nvram", "kernel", "initrd")
_TPM_DIR = "/var/lib/libvirt/swtpm"
_TPM_STATEFILE = "statefile"  # the state of a `<source type='file'>` device
# What swtpm keeps in its state directory; locks and temp files are not state.
_TPM_FILE = re.compile(r"^tpm[0-9.]*-[0-9]+\.(?:permall|volatilestate|savestate)$")

# Runs on the hypervisor as `sh -c HOST_SCRIPT sh <op> <path> [max bytes]`.
# Exit 3: nothing there to read or list. Exit 17: write found the path taken.
HOST_SCRIPT = """\
set -eu
umask 077
op=$1 path=$2
case $op in
read)
    [ -f "$path" ] || exit 3
    size=$(stat -L -c %s -- "$path")
    [ "$size" -le "$3" ] || {
        echo "nc-backup: $path is $size bytes, more than $3" >&2
        exit 1
    }
    exec cat -- "$path"
    ;;
list)
    [ -d "$path" ] || exit 3
    exec ls -1 -- "$path"
    ;;
write)
    [ ! -e "$path" ] && [ ! -L "$path" ] || exit 17
    dir=$(dirname -- "$path")
    # As libvirt lays out TPM state: parents others may pass through, a
    # private directory for the files. It hands both to the emulator's user.
    (umask 066 && mkdir -p -- "$(dirname -- "$dir")")
    [ -d "$dir" ] || mkdir -m 700 -- "$dir"
    set -C
    cat >"$path"
    ;;
*)
    exit 64
    ;;
esac
"""


class InvalidPath(ValueError):
    """A host path that is not safe to read or write."""


def _checked(path: str) -> str:
    bad = not path.startswith("/") or ".." in path.split("/")
    if bad or any(c in path for c in "\0\n"):
        raise InvalidPath(f"invalid host path {path!r}")
    return path


def host_argv(op: str, path: str) -> list[str]:
    """The argv that reads, lists or writes `path` on the hypervisor."""
    limit = [str(MAX_BYTES)] if op == "read" else []
    return ["sh", "-c", HOST_SCRIPT, "sh", op, _checked(path), *limit]


def saved_name(name: str, point: int | str) -> str:
    """Chain file holding host file `name` as saved with backup `point` (a
    restore point's number or a differential's ident)."""
    return f"{name}.{POINT_NAME}.{point}"


def boot_files(xml: str) -> dict[str, str]:
    """Saved name → host path of the files the domain's `<os>` names."""
    files: dict[str, str] = {}
    for setting in _BOOT:
        path = (ET.fromstring(xml).findtext(f"os/{setting}") or "").strip()
        if not path:
            continue  # absent, or NVRAM on a block or network device
        name = posixpath.basename(_checked(path))
        if not name or files.get(name, path) != path:
            raise InvalidPath(f"the domain's {setting} {path!r} can't be saved")
        files[name] = path
    return files


def guest_info(stdout: str) -> dict[str, str]:
    """What the guest agent reports, from `virsh guestinfo` (`key : value`)."""
    pairs = (line.split(":", 1) for line in stdout.splitlines() if ":" in line)
    return {key.strip(): value.strip() for key, value in pairs}


def windows_volumes(info: dict[str, str]) -> list[str]:
    """Drive letters (`C:`) of a Windows guest's filesystems."""
    if info.get("os.id") != "mswindows":
        return []
    mounts = (v for k, v in info.items() if re.fullmatch(r"fs\.\d+\.mountpoint", k))
    return sorted({m[:2] for m in mounts if re.fullmatch(r"[A-Za-z]:\\?", m)})


@dataclass(frozen=True)
class Tpm:
    """An emulated TPM's state on the hypervisor."""

    path: str  # the state directory, or the one state file
    is_file: bool
    secret: str  # libvirt secret the state is encrypted with, "" when not

    def host_path(self, name: str) -> str:
        return self.path if self.is_file else f"{self.path}/{tpm_file(name)}"


def tpm(xml: str, uuid: str) -> Tpm | None:
    """The domain's emulated TPM, None without one. A passthrough device has
    no state. `uuid` places the state when the domain names no path."""
    for backend in ET.fromstring(xml).findall("devices/tpm/backend"):
        if backend.get("type") != "emulator":
            continue
        encryption = backend.find("encryption")
        secret = encryption.get("secret", "") if encryption is not None else ""
        source = backend.find("source")
        path = source.get("path") if source is not None else None
        if path and source is not None:
            return Tpm(_checked(path), source.get("type") == "file", secret)
        version = "tpm1.2" if backend.get("version") == "1.2" else "tpm2"
        return Tpm(f"{_TPM_DIR}/{uuid}/{version}", False, secret)
    return None


def tpm_file(name: str) -> str:
    """`name` when it is a file of swtpm's state; raises otherwise."""
    if name != _TPM_STATEFILE and not _TPM_FILE.match(name):
        raise InvalidPath(f"not a TPM state file: {name!r}")
    return name


def tpm_files(device: Tpm, listing: str) -> dict[str, str]:
    """Saved name → host path of the device's state files, from the `list`
    output of its directory (unused for a single state file)."""
    if device.is_file:
        return {f"{TPM_PREFIX}{_TPM_STATEFILE}": device.path}
    names = sorted(n for n in listing.split("\n") if _TPM_FILE.match(n))
    return {f"{TPM_PREFIX}{n}": f"{device.path}/{n}" for n in names}


def saved_tpm_files(names: list[str], point: int | str) -> dict[str, str]:
    """State file name → chain file, for the TPM files saved with `point`."""
    suffix = saved_name("", point)
    found = {}
    for name in names:
        if name.startswith(TPM_PREFIX) and name.endswith(suffix):
            found[tpm_file(name[len(TPM_PREFIX) : -len(suffix)])] = name
    return found
