"""Browse and delete available backups from the filesystem.

Filesystem-derived (never the SQLite history), so it works even if `history.db` is
gone. Layout under a VM: `{backup_dir}/{uuid}/{rotation}/{chain}/` plus reserved
`checkpoints/` and `logs/` dirs (skipped). Each chain (a full + its increments)
is a self-contained, independently deletable unit.

A `{uuid}/` dir whose uuid is in no cluster is an **orphan** (its VM was
deleted from config): still browsable, restorable and prunable. Deleting a VM
writes `{uuid}/meta.json` (last-known name/cluster, `raw`, `deleted_at`) so
orphans keep a display name; `{backup_dir}/state/` (the job DB) is reserved.
"""

from __future__ import annotations

import calendar
import contextlib
import datetime
import json
import logging
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import tempfile
import uuid as uuidlib
from collections.abc import Callable, Iterable
from typing import Any

from ..ceph import rbd, rbddiff
from ..util import make_runner
from . import storage

logger = logging.getLogger(__name__)

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]

# Non-backup dirs living alongside rotation periods under {uuid}/.
_RESERVED = {"checkpoints", "logs"}
# Non-VM dirs living alongside the per-uuid dirs under {backup_dir}/.
_TOP_RESERVED = {"state"}
# Last-known VM metadata, written when the VM is deleted from config.
_META = "meta.json"
# Per-chain marker (records the engine and what compression the chain's base
# was written with). A non-.data name, so chain parsing ignores it; see
# `write_chain_meta`.
_CHAIN_META = "chain.meta.json"


def _components_safe(*names: str) -> bool:
    """True only if every path component is a single, safe segment.

    uuid/rotation/chain arrive straight from API/CLI input, so fail closed:
    reject empty, '.'/'..', absolute, or separator/NUL-bearing components that
    could escape {backup_dir} into shutil.rmtree or an arbitrary read. Callers
    treat a False here as "no such backup" (their normal absent path).
    """
    for name in names:
        if (
            not name
            or name in (".", "..")
            or "/" in name
            or "\\" in name
            or "\x00" in name
            or os.sep in name
            or (os.altsep is not None and os.altsep in name)
        ):
            return False
    return True


_default_runner = make_runner(60)


def _iso(mtime: float) -> str:
    return datetime.datetime.fromtimestamp(mtime, datetime.UTC).isoformat()


def _entry_is_dir(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_dir(follow_symlinks=False)
    except OSError:
        return False


def _subdirs(path: str | os.PathLike[str]) -> list[os.DirEntry[str]]:
    """Immediate subdirectory entries of `path` (empty if missing/unreadable)."""
    try:
        with os.scandir(os.fspath(path)) as it:
            return [e for e in it if _entry_is_dir(e)]
    except OSError:
        return []


def _scandir_files(path: str | os.PathLike[str]) -> list[tuple[str, int, float]]:
    """(name, size, mtime) for regular files directly in `path`, one stat each.

    Non-recursive (chain files are flat) and single-stat per entry — the cheap
    path for a chain's size + file list on NFS (see storage.iter_files)."""
    files: list[tuple[str, int, float]] = []
    with contextlib.suppress(OSError), os.scandir(os.fspath(path)) as it:
        for entry in it:
            try:
                if entry.is_file(follow_symlinks=False):
                    st = entry.stat()
                    files.append((entry.name, st.st_size, st.st_mtime))
            except OSError:
                continue
    return files


ChainEntry = dict[str, Any]
_ChainKey = tuple[str, str, str]  # (uuid, rotation, chain)


class ChainSizeCache:
    """mtime-keyed cache of per-chain listings, to skip re-stat'ing on refresh.

    A chain's `.data` files are immutable once written, so an unchanged directory
    mtime means unchanged size/points/restore points. On a high-latency volume that
    turns every `list_chains` after the first into a dir-mtime check per chain
    rather than an O(files) stat storm.

    Cycle-scoped: `begin()` rotates the current generation to previous, so deleted
    chains fall out after a refresh. In-memory and always rebuildable, keeping the
    catalog filesystem-derived and DB-independent.
    """

    def __init__(self) -> None:
        self._cur: dict[_ChainKey, tuple[float, ChainEntry]] = {}
        self._prev: dict[_ChainKey, tuple[float, ChainEntry]] = {}

    def begin(self) -> None:
        """Start a new refresh generation (call once per full walk)."""
        self._prev, self._cur = self._cur, {}

    def get(self, key: _ChainKey, mtime: float) -> ChainEntry | None:
        """Cached entry for `key` if its dir mtime is unchanged, else None. Checks
        the current generation first, so repeat lookups within one walk hit without
        re-stat'ing."""
        hit = self._cur.get(key) or self._prev.get(key)
        if hit is not None and hit[0] == mtime:
            self._cur[key] = hit  # carry it into this generation
            return hit[1]
        return None

    def put(self, key: _ChainKey, mtime: float, entry: ChainEntry) -> None:
        self._cur[key] = (mtime, entry)


def chain_path(
    backup_dir: pathlib.Path, uuid: str, rotation: str, chain: str
) -> pathlib.Path:
    return pathlib.Path(backup_dir) / uuid / rotation / chain


def write_chain_meta(
    chain_dir: pathlib.Path | str,
    compress: bool,
    compress_level: int | None,
    *,
    engine: str = "virtnbd",
    disks: dict[str, str] | None = None,
) -> None:
    """Record how a chain was written in its `chain.meta.json` (best-effort).

    Written when the chain's base full/copy is created: the engine, the
    compression of that base (later files may differ) and, for an
    RBD chain, each disk's image. Atomic (tmp + rename); never raises, so a
    write hiccup can't fail the backup — an unmarked chain reads as a
    virtnbd chain.
    """
    chain_dir = pathlib.Path(chain_dir)
    if not chain_dir.is_dir():
        return
    payload: dict[str, Any] = {
        "engine": engine,
        "compress": bool(compress),
        "compress_level": compress_level,
    }
    if disks is not None:
        payload["disks"] = disks
    try:
        _persist_meta(chain_dir, payload, _CHAIN_META)
    except OSError as exc:
        logger.warning("could not write chain meta in %s: %s", chain_dir, exc)


def read_chain_meta(chain_dir: pathlib.Path | str) -> dict[str, Any] | None:
    """A chain's marker (engine, compression), or None if absent/unreadable."""
    path = pathlib.Path(chain_dir) / _CHAIN_META
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None  # unmarked chain (pre-feature or a failed marker write)
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("unreadable %s in %s: %s", _CHAIN_META, chain_dir, exc)
        return None
    return data if isinstance(data, dict) else None


def chain_engine(chain_dir: pathlib.Path | str) -> str:
    """The engine that wrote a chain: "rbd", else "virtnbd" (also when unmarked)."""
    meta = read_chain_meta(chain_dir)
    return "rbd" if meta is not None and meta.get("engine") == "rbd" else "virtnbd"


def chain_ceph_pools(chain_dir: pathlib.Path | str) -> list[str]:
    """The Ceph pools holding the images an RBD chain backs up; none for any
    other chain."""
    return _ceph_pools(read_chain_meta(chain_dir) or {})


def _ceph_pools(meta: dict[str, Any]) -> list[str]:
    disks = meta.get("disks")
    specs = disks.values() if isinstance(disks, dict) else []
    return sorted({s.split("/")[0] for s in specs if isinstance(s, str)})


# virtnbdbackup data files: <disk>.<level>[.<checkpointName>].data — full/copy
# carry no checkpoint segment; inc embeds the checkpoint name that
# `virtnbdrestore --until` matches (e.g. "virtnbdbackup.1"). A diff is named
# after a timestamp (RBD: "ncbackup.<point>-<timestamp>"), which never parses
# as a checkpoint number: a diff is not a restore point.
_DATA_FILE_RE = re.compile(
    r"^(?P<disk>.+?)\.(?P<level>full|copy|inc|diff)(?:\.(?P<cpt>.+))?\.data$"
)


def _parse_data_files(names: Iterable[str]) -> list[re.Match[str]]:
    """Regex matches for a chain's `.data` filenames; non-matches dropped.

    Parse once, then feed the matches to `_disks_from_matches` /
    `_points_from_matches` so a chain's names aren't re-matched per field.
    """
    return [m for name in names if (m := _DATA_FILE_RE.match(name))]


def _disks_from_matches(matches: Iterable[re.Match[str]]) -> list[str]:
    """Target dev names present in a chain (sorted)."""
    return sorted({m.group("disk") for m in matches})


def _complete_points(
    meta: dict[str, Any], matches: list[re.Match[str]]
) -> list[re.Match[str]]:
    """Only advertise RBD points present on every disk through that increment."""
    if meta.get("engine") != "rbd":
        return matches
    saved = meta.get("disks")
    if not isinstance(saved, dict) or not saved:
        return []
    disks = set(saved)
    present: dict[tuple[str, str | None], set[str]] = {}
    for m in matches:
        present.setdefault((m["level"], m["cpt"]), set()).add(m["disk"])
    if not any(present.get((base, None)) == disks for base in ("full", "copy")):
        return []
    valid = set()
    for i in range(1, len(present) + 1):
        token = f"{rbd.POINT_NAME}.{i}"
        if present.get(("inc", token)) != disks:
            break
        valid.add(token)
    return [
        m
        for m in matches
        if present[m["level"], m["cpt"]] == disks
        and (m["level"] != "inc" or m["cpt"] in valid)
    ]


def rbd_complete(path: pathlib.Path) -> bool:
    matches = _parse_data_files(f.name for f in path.iterdir() if f.is_file())
    return bool(matches) and len(
        _complete_points(read_chain_meta(path) or {}, matches)
    ) == len(matches)


def chain_disks(names: Iterable[str]) -> list[str]:
    """Target dev names present in a chain, from its .data filenames (sorted)."""
    return _disks_from_matches(_parse_data_files(names))


def saved_definition(chain_dir: pathlib.Path, until: str | None = None) -> str:
    """The domain XML saved with restore point `until`, or the newest one.
    Raises ValueError when the chain has none to read."""
    configs = {p.name: p for p in chain_dir.glob("vmconfig.*.xml")}
    try:
        config = (
            configs[f"vmconfig.{until}.xml"]
            if until
            else max(configs.values(), key=lambda p: p.stat().st_mtime)
        )
        return config.read_text(encoding="utf-8")
    except (KeyError, ValueError, OSError) as exc:
        raise ValueError(
            f"no usable VM definition saved with this backup: {exc}"
        ) from None


def last_point(chain_dir: pathlib.Path) -> int | None:
    """Number of a chain's newest restore point (0 = only the base), or None
    when it has no base."""
    try:
        matches = _parse_data_files(f.name for f in chain_dir.iterdir())
    except OSError:
        return None
    if not any(m.group("level") in ("full", "copy") for m in matches):
        return None
    points = [0]
    for m in matches:
        with contextlib.suppress(IndexError, ValueError):
            points.append(int((m.group("cpt") or "").rsplit(".", 1)[1]))
    return max(points)


def rbd_dump(
    chain_dir: pathlib.Path, *, data_size: bool = True
) -> list[dict[str, Any]]:
    """An RBD chain's data files as `virtnbdrestore -o dump`-shaped records, so
    size accounting reads both engines the same way. `dataSize` comes from each
    file's index, or a walk of a file without one; without it only their headers
    are read. Unreadable files are
    left out."""
    records: list[dict[str, Any]] = []
    for f in sorted(chain_dir.iterdir()):
        m = _DATA_FILE_RE.match(f.name)
        if not m:
            continue
        try:
            diff = rbddiff.load(f) if data_size else rbddiff.read(f, header_only=True)
        except OSError, rbddiff.DiffError:
            continue
        record = {
            "diskName": m.group("disk"),
            "virtualSize": diff.size,
            "fromSnapshot": diff.from_snap,
            "toSnapshot": diff.to_snap,
            "file": f.name,
        }
        if data_size:
            record["dataSize"] = diff.data_bytes
        records.append(record)
    return records


def _points_from_matches(
    matches: Iterable[re.Match[str]], *, incomplete: bool = False
) -> list[str]:
    """Checkpoint tokens valid as `virtnbdrestore --until`, oldest → newest.

    The base full/copy is checkpoint 0 (`<name>.0`); each inc/diff embeds its
    own checkpoint name. Returns [] for a single-backup chain (no increments) —
    there's no intermediate point to pick, so "the whole chain" is the only
    option.
    """
    has_base = False
    base_name: str | None = None
    incs: dict[int, str] = {}
    for m in matches:
        if m.group("level") in ("full", "copy"):
            has_base = True
        elif m.group("cpt"):
            cpt = m.group("cpt")
            try:
                n = int(cpt.rsplit(".", 1)[1])
            except IndexError, ValueError:
                continue
            incs[n] = cpt
            base_name = base_name or cpt.rsplit(".", 1)[0]
    if has_base and incomplete and not incs:
        return [f"{rbd.POINT_NAME}.0"]
    if not has_base or not incs:
        return []
    return [f"{base_name}.0"] + [incs[n] for n in sorted(incs)]


def _point_times(
    files: Iterable[tuple[str, float]], *, incomplete: bool = False
) -> dict[str, float]:
    """Map each restore-point token to when it was written (epoch seconds).

    A point's data spans one `.data` file per disk, written together; use the
    newest mtime among them. Tokens match `_points_from_matches` (base →
    "<name>.0", increments → their checkpoint token) so the two align; returns
    {} for a chain with no increments (no intermediate point to date).
    """
    has_base = False
    base_name: str | None = None
    base_mtime = 0.0
    inc_mtime: dict[str, float] = {}
    for name, mtime in files:
        m = _DATA_FILE_RE.match(name)
        if not m:
            continue
        if m.group("level") in ("full", "copy"):
            has_base = True
            base_mtime = max(base_mtime, mtime)
        elif cpt := m.group("cpt"):
            inc_mtime[cpt] = max(inc_mtime.get(cpt, 0.0), mtime)
            base_name = base_name or cpt.rsplit(".", 1)[0]
    times: dict[str, float] = {}
    if incomplete and not base_name:
        base_name = rbd.POINT_NAME
    if has_base and base_name is not None:
        times[f"{base_name}.0"] = base_mtime
    times.update(inc_mtime)
    return times


def _point_count_from_matches(matches: Iterable[re.Match[str]]) -> int:
    """Number of restore points in a chain, independent of disk count.

    A point-in-time backup writes one `.data` file *per disk*, so counting files
    inflates by the disk count. A restore point is the base (checkpoint 0) plus
    one per distinct increment checkpoint token, shared across disks. Unlike
    `_points_from_matches`, a lone full/copy counts as 1 (it is restorable). A
    chain with no base is unrestorable → 0.
    """
    has_base = False
    cpts: set[str] = set()
    for m in matches:
        if m.group("level") in ("full", "copy"):
            has_base = True
        elif m.group("cpt"):
            cpts.add(m.group("cpt"))
    return 1 + len(cpts) if has_base else 0


def restore_points(
    backup_dir: pathlib.Path, uuid: str, rotation: str, chain: str
) -> list[str]:
    """Restore points of a chain on disk (empty if it doesn't exist)."""
    if not _components_safe(uuid, rotation, chain):
        return []
    cdir = chain_path(backup_dir, uuid, rotation, chain)
    if not cdir.is_dir():
        return []
    matches = _parse_data_files(f.name for f in cdir.iterdir() if f.is_file())
    valid = _complete_points(read_chain_meta(cdir) or {}, matches)
    return _points_from_matches(valid, incomplete=len(valid) != len(matches))


def chain_data_files(
    backup_dir: pathlib.Path,
    uuid: str,
    rotation: str,
    chain: str,
    disk: str,
    *,
    until: str | None = None,
) -> list[pathlib.Path]:
    """Ordered `.data` files to hand `virtnbdmap -f` for one disk of a chain.

    The base (full/copy) first, then the increments in checkpoint order. `until`
    is a restore-point token from `restore_points` (e.g. `virtnbdbackup.2`, or the
    base `…​.0`); increments past its checkpoint number are dropped. `until=None`
    maps the whole chain (latest state): for an RBD chain that ends with the
    newest differential taken since the last increment. Empty if the disk has
    no base image.
    """
    if not _components_safe(uuid, rotation, chain):
        return []
    cdir = chain_path(backup_dir, uuid, rotation, chain)
    if not cdir.is_dir():
        return []
    base: pathlib.Path | None = None
    incs: dict[int, pathlib.Path] = {}
    diffs: dict[tuple[int, int], pathlib.Path] = {}  # (point, timestamp) → file
    for f in cdir.iterdir():
        m = _DATA_FILE_RE.match(f.name)
        if not m or m.group("disk") != disk:
            continue
        if m.group("level") in ("full", "copy"):
            base = f
        elif m.group("cpt"):
            try:
                token = m.group("cpt").rsplit(".", 1)[1]
                if m.group("level") == "diff":
                    point, stamp = token.split("-")
                    diffs[int(point), int(stamp)] = f
                else:
                    incs[int(token)] = f
            except IndexError, ValueError:
                continue
    if base is None:
        return []
    limit: int | None = None
    if until is not None:
        try:
            limit = int(
                until.rsplit(".", 1)[1]
            )  # "virtnbdbackup.2" → 2; base "….0" → 0
        except IndexError, ValueError:
            limit = None
    ordered = [base]
    for n in sorted(incs):
        if limit is not None and n > limit:
            break
        ordered.append(incs[n])
    # Each differential holds everything since its point: only the newest counts.
    last = max(incs, default=0)
    if limit is None and (
        newest := max((k for k in diffs if k[0] == last), default=None)
    ):
        ordered.append(diffs[newest])
    return ordered


def list_chains(
    backup_dir: pathlib.Path,
    uuid: str,
    *,
    size_cache: ChainSizeCache | None = None,
) -> list[dict[str, Any]]:
    """All chains for a VM, newest first.

    Filesystem-derived (no external tools), but it stats every file of every
    chain to sum sizes — O(files) syscalls, so callers on an event loop must
    offload it. Pass a `size_cache` to reuse an unchanged chain's listing (keyed
    on its dir mtime) and skip that stat storm on a repeat walk.
    """
    if not _components_safe(uuid):
        return []
    root = pathlib.Path(backup_dir) / uuid
    chains: list[dict[str, Any]] = []
    if not root.is_dir():
        return chains
    for period in _subdirs(root):
        if period.name in _RESERVED:
            continue
        for chain in _subdirs(period.path):
            mtime = chain.stat().st_mtime
            key = (uuid, period.name, chain.name)
            if (
                size_cache is not None
                and (hit := size_cache.get(key, mtime)) is not None
            ):
                chains.append(hit)
                continue
            files = _scandir_files(chain.path)  # [(name, size, mtime)] — 1 stat each
            names = [name for name, _, _ in files]
            meta = read_chain_meta(chain.path) or {}
            raw = _parse_data_files(names)
            matches = _complete_points(meta, raw)
            valid = {m.string for m in matches}
            entry = {
                "rotation": period.name,
                "chain": chain.name,
                "size_bytes": sum(size for _, size, _ in files),
                "points": _point_count_from_matches(matches),
                "restore_points": _points_from_matches(
                    matches, incomplete=len(matches) != len(raw)
                ),
                "restore_point_times": {
                    tok: _iso(mt)
                    for tok, mt in _point_times(
                        ((name, ftime) for name, _, ftime in files if name in valid),
                        incomplete=len(matches) != len(raw),
                    ).items()
                },
                "disks": _disks_from_matches(matches),
                "engine": "rbd" if meta.get("engine") == "rbd" else "virtnbd",
                "ceph_pools": _ceph_pools(meta),
                "modified": _iso(mtime),
                "mtime": mtime,  # cache/read-model key (see ChainSizeCache)
            }
            if size_cache is not None:
                size_cache.put(key, mtime, entry)
            chains.append(entry)
    chains.sort(
        key=lambda c: (_chain_start(c), c["chain"], c["rotation"]), reverse=True
    )
    return chains


def list_chains_all(
    repos: "Iterable[tuple[str, pathlib.Path]]",
    uuid: str,
    *,
    size_cache: ChainSizeCache | None = None,
) -> list[dict[str, Any]]:
    """All chains for a VM across repositories, newest-first, each tagged with
    its `repository`. `repos` is an iterable of (name, dir). The same rotation/
    chain name can exist in more than one repository, so `repository` is part of
    a chain's identity here."""
    chains: list[dict[str, Any]] = []
    for name, backup_dir in repos:
        for entry in list_chains(backup_dir, uuid, size_cache=size_cache):
            chains.append({**entry, "repository": name})
    chains.sort(
        key=lambda c: (_chain_start(c), c["chain"], c["rotation"]), reverse=True
    )
    return chains


def chain_detail(
    backup_dir: pathlib.Path,
    uuid: str,
    rotation: str,
    chain: str,
    restore_command: str = "virtnbdrestore",
    *,
    runner: Runner = _default_runner,
) -> dict[str, Any] | None:
    """Per-chain detail: file listing + per-file records (`virtnbdrestore -o
    dump`, or the headers of an RBD chain's files: a walk of a large chain
    takes as long as reading it)."""
    if not _components_safe(uuid, rotation, chain):
        return None
    cdir = chain_path(backup_dir, uuid, rotation, chain)
    if not cdir.is_dir():
        return None
    stats = [
        (f.name, st.st_size, st.st_mtime)
        for f in cdir.iterdir()
        if f.is_file()
        and f.name != _CHAIN_META  # internal marker, not a chain file
        and (st := f.stat())
    ]
    files = sorted(
        ({"name": name, "size_bytes": size} for name, size, _ in stats),
        key=lambda f: str(f["name"]),
    )
    dump: list[dict[str, Any]] | None = None
    meta = read_chain_meta(cdir) or {}
    engine = "rbd" if meta.get("engine") == "rbd" else "virtnbd"
    if engine == "rbd":
        dump = rbd_dump(cdir, data_size=False)
    else:
        try:
            result = runner(
                shlex.split(restore_command) + ["--json", "-i", str(cdir), "-o", "dump"]
            )
            dump = parse_dump(result.stdout) if result.returncode == 0 else None
        except OSError, subprocess.SubprocessError:
            dump = None
    raw = _parse_data_files(str(f["name"]) for f in files)
    matches = _complete_points(meta, raw)
    valid = {m.string for m in matches}
    return {
        "rotation": rotation,
        "chain": chain,
        "files": files,
        "restore_points": _points_from_matches(
            matches, incomplete=len(matches) != len(raw)
        ),
        "restore_point_times": {
            tok: _iso(mt)
            for tok, mt in _point_times(
                ((name, mtime) for name, _, mtime in stats if name in valid),
                incomplete=len(matches) != len(raw),
            ).items()
        },
        "disks": _disks_from_matches(matches),
        "engine": engine,
        "dump": dump,
    }


def parse_dump(stdout: str | None) -> list[dict[str, Any]] | None:
    """The records `virtnbdrestore -o dump` prints on stdout: a JSON array with
    one object per data file. None when the output isn't that."""
    try:
        data = json.loads(stdout or "")
    except ValueError:
        return None
    if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
        return None
    return data


def parse_dump_stats(dump: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    """Aggregate logical sizes from `virtnbdrestore -o dump` records.

    Sums `dataSize` (logical backed-up bytes) across every data-file record and
    takes each disk's largest `virtualSize`. Returns None when no record is
    usable (callers store NULL, never fail).
    """
    logical = 0
    virtual: dict[str, int] = {}
    found = False
    for rec in dump or []:
        size = rec.get("dataSize")
        disk = rec.get("diskName")
        if not isinstance(size, int) or disk is None:
            continue
        found = True
        logical += size
        vsz = rec.get("virtualSize")
        if isinstance(vsz, int):
            virtual[str(disk)] = max(virtual.get(str(disk), 0), vsz)
    if not found:
        return None
    return {"logical_bytes": logical, "virtual_bytes": sum(virtual.values())}


def chain_stored_bytes(chain_dir: pathlib.Path | str) -> int | None:
    """On-disk bytes of a chain's `.data` stream files (the compressed size).

    Only the stream payload counts — checksums/config XML would skew the
    compression ratio. None when the dir is unreadable or holds no data files.
    """
    total = 0
    found = False
    try:
        for f in pathlib.Path(chain_dir).iterdir():
            if f.name.endswith(".data") and f.is_file():
                total += f.stat().st_size
                found = True
    except OSError:
        return None
    return total if found else None


def delete_chain(
    backup_dir: pathlib.Path, uuid: str, rotation: str, chain: str
) -> bool:
    """Delete a whole chain folder; returns False if it doesn't exist."""
    if not _components_safe(uuid, rotation, chain):
        return False
    cdir = chain_path(backup_dir, uuid, rotation, chain)
    if not cdir.is_dir():
        return False
    shutil.rmtree(cdir)
    period = cdir.parent  # drop the rotation-period dir if now empty
    if period.is_dir() and not any(period.iterdir()):
        period.rmdir()
    return True


def vm_report(
    backup_dir: pathlib.Path,
    uuid: str,
    *,
    size_cache: ChainSizeCache | None = None,
    chains: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Storage summary for one VM in a single tree walk.

    Chain count / restore points / oldest+newest timestamps plus total used
    bytes (the chains, plus the `checkpoints/`/`logs/` overhead and
    `meta.json`). Feeds the storage view, which needs all of this per VM —
    computing it here avoids a second full stat-walk per VM
    (`storage.vm_usage`). Pass a `size_cache` to reuse unchanged chains'
    listings across refreshes, or `chains` when the caller already listed them
    (skips the re-list entirely).
    """
    if chains is None:
        chains = list_chains(backup_dir, uuid, size_cache=size_cache)
    root = pathlib.Path(backup_dir) / uuid
    used = sum(c["size_bytes"] for c in chains)
    for name in _RESERVED:
        sub = root / name
        if sub.is_dir():
            used += storage.dir_size(sub)
    meta = root / _META
    if meta.is_file():
        used += meta.stat().st_size
    return {
        "used_bytes": used,
        "chains": len(chains),
        "points": sum(c["points"] for c in chains),
        "newest": chains[0]["modified"] if chains else None,
        # Oldest restore point still on disk: the oldest chain's start.
        "oldest": _chain_start(chains[-1]).isoformat() if chains else None,
    }


# ---- retention --------------------------------------------------------------


def _chain_key(chain: dict[str, Any] | None) -> tuple[str | None, str, str] | None:
    """Stable identity of a chain listing entry (repository + path components).

    Includes `repository` (present on cross-repository listings, else None) so
    the same rotation/chain name in two repositories are distinct chains."""
    if chain is None:
        return None
    return (chain.get("repository"), chain["rotation"], chain["chain"])


def _chain_start(chain: dict[str, Any]) -> datetime.datetime:
    """When a chain began: parsed from its timestamp folder name, else mtime."""
    try:
        return datetime.datetime.strptime(chain["chain"], "%Y%m%d_%H%M%S").replace(
            tzinfo=datetime.UTC
        )
    except ValueError:
        return datetime.datetime.fromisoformat(chain["modified"])


def _age_cutoff(now: datetime.datetime, count: int, unit: str) -> datetime.datetime:
    if unit == "days":
        return now - datetime.timedelta(days=count)
    if unit == "weeks":
        return now - datetime.timedelta(weeks=count)
    if unit == "months":  # calendar months, day clamped (e.g. Mar 31 → Feb 28)
        total = now.year * 12 + (now.month - 1) - count
        year, month0 = divmod(total, 12)
        month = month0 + 1
        day = min(now.day, calendar.monthrange(year, month)[1])
        return now.replace(year=year, month=month, day=day)
    raise ValueError(f"unknown retention unit '{unit}'")


def _select_victims(
    chains: list[dict[str, Any]], count: int, unit: str, now: datetime.datetime | None
) -> list[dict[str, Any]]:
    """Victims from a newest-first chains list, never the newest functional one.

    Works on a single repo's chains or a cross-repository union (chains tagged
    with `repository`); the newest-functional safety invariant holds over
    whichever set is passed."""
    if unit == "rotations":
        victims = chains[count:]
    else:
        cutoff = _age_cutoff(
            now if now is not None else datetime.datetime.now(datetime.UTC), count, unit
        )
        victims = [c for c in chains if _chain_start(c) < cutoff]
    # Match on the stable key, not object identity, so the safety invariant holds
    # even if the victim dicts are ever re-materialized.
    newest_functional = _chain_key(next((c for c in chains if c["points"] > 0), None))
    return [c for c in victims if _chain_key(c) != newest_functional]


def apply_retention_all(
    repos: "Iterable[tuple[str, pathlib.Path]]",
    uuid: str,
    count: int,
    unit: str,
    *,
    now: datetime.datetime | None = None,
    delete: bool = True,
) -> list[dict[str, Any]]:
    """Apply retention to the UNION of a VM's chains across repositories.

    A VM's chains may span repositories (its repository can change over time);
    the policy applies to all of them together, keeping the overall newest
    functional chain. Returns victims, each tagged with its `repository`.
    """
    repos = list(repos)
    chains = list_chains_all(repos, uuid)  # newest-first across repos, tagged
    victims = _select_victims(chains, count, unit, now)
    if delete:
        dir_by_name = {name: d for name, d in repos}
        for chain in victims:
            backup_dir = dir_by_name.get(chain.get("repository"))
            if backup_dir is not None:
                delete_chain(backup_dir, uuid, chain["rotation"], chain["chain"])
    return victims


# ---- orphaned VMs (on disk but not in config) -------------------------------


def _is_uuid(name: str) -> bool:
    try:
        uuidlib.UUID(name)
    except ValueError:
        return False
    return True


def vm_dirs(backup_dir: pathlib.Path) -> list[str]:
    """Names of the per-uuid dirs under `backup_dir`. Only UUID-parseable names
    count: a repository dir may also hold `state/`, `logs/` or operator files,
    none of which are VM backups."""
    root = pathlib.Path(backup_dir)
    if not root.is_dir():
        return []
    return sorted(d.name for d in root.iterdir() if d.is_dir() and _is_uuid(d.name))


def _persist_meta(
    root: pathlib.Path, payload: dict[str, Any], filename: str = _META
) -> None:
    """Atomically write `payload` to `{root}/{filename}` (tmp + rename), so a
    crash can't leave a half-written file."""
    fd, tmp = tempfile.mkstemp(dir=root, prefix=".meta-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(tmp, root / filename)
    except BaseException:
        pathlib.Path(tmp).unlink(missing_ok=True)
        raise


def write_meta(
    backup_dir: pathlib.Path,
    uuid: str,
    *,
    name: str | None,
    cluster: str | None,
    raw: bool,
    deleted_at: str | None,
) -> None:
    """Merge last-known identity into `{uuid}/meta.json` (atomic).

    No-op when the VM has no backup dir (nothing on disk → no orphan). Merges
    over any existing meta so a partial update never drops known fields: a
    `None` name/cluster keeps the previously recorded value (never clobbers a
    good name with a blank); `raw`/`deleted_at` are set as given. The
    `{**existing, ...}` base also preserves any field a later version adds.
    """
    root = pathlib.Path(backup_dir) / uuid
    if not root.is_dir():
        return
    existing = read_meta(backup_dir, uuid) or {}
    payload: dict[str, Any] = {
        **existing,
        "name": name if name is not None else existing.get("name"),
        "cluster": cluster or existing.get("cluster"),
        "raw": raw,
        "deleted_at": deleted_at,
    }
    _persist_meta(root, payload)


def read_meta(backup_dir: pathlib.Path, uuid: str) -> dict[str, Any] | None:
    """Last-known metadata for a uuid, or None if absent/corrupt."""
    path = pathlib.Path(backup_dir) / uuid / _META
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None  # no meta is normal (VM never deleted from config)
    except (OSError, json.JSONDecodeError) as exc:
        # A present-but-unreadable meta.json means the orphan loses its
        # display name/cluster — say so instead of silently degrading.
        logger.warning("unreadable %s for %s: %s", _META, uuid, exc)
        return None
    return data if isinstance(data, dict) else None


def trim_to_newest_chain(backup_dir: pathlib.Path, uuid: str) -> int:
    """Delete all of a VM's chains except the newest *functional* one.

    Functional = holds at least one completed `.data` file, i.e. at least one
    backup of the chain succeeded. A newer chain dir without any (left by a
    crashed/interrupted run that never completed) is worthless for restore and
    must not shadow the older good chain — it is deleted instead of kept. If
    no chain is functional, all are deleted. Returns how many were deleted.
    """
    chains = list_chains(backup_dir, uuid)  # newest first
    keep = _chain_key(next((c for c in chains if c["points"] > 0), None))
    deleted = 0
    for chain in chains:
        if _chain_key(chain) == keep:
            continue
        delete_chain(backup_dir, uuid, chain["rotation"], chain["chain"])
        deleted += 1
    return deleted


def orphan_vm(
    backup_dir: pathlib.Path, uuid: str, *, name: str | None, cluster: str, raw: bool
) -> str | None:
    """Disk phase of deleting a VM from config: record last-known metadata and
    trim its backups to the newest functional chain, leaving it as an orphan.

    Runs *after* the config change is persisted — a failure here only leaves
    extra chains behind (visible and prunable), whereas trimming first could
    destroy chains and then fail to persist the delete. Returns an error
    string instead of raising so a cluster deletion can attempt every VM.
    """
    try:
        deleted_at = datetime.datetime.now(datetime.UTC).isoformat()
        write_meta(
            backup_dir, uuid, name=name, cluster=cluster, raw=raw, deleted_at=deleted_at
        )
        trim_to_newest_chain(backup_dir, uuid)
    except OSError as exc:
        # Also log it: the API surfaces this as a 500 to the caller, but a
        # handled HTTPException leaves no trace in the server log.
        logger.error("orphaning %s: trim/meta failed: %s", uuid, exc)
        return f"{uuid}: {exc}"
    return None


def delete_vm_dir(backup_dir: pathlib.Path, uuid: str) -> bool:
    """Prune a VM entirely: remove `{backup_dir}/{uuid}` and everything in it."""
    # Never let a crafted "uuid" nuke the job DB or escape the backup dir.
    if uuid in _TOP_RESERVED or not _components_safe(uuid):
        return False
    root = pathlib.Path(backup_dir) / uuid
    if not root.is_dir():
        return False
    shutil.rmtree(root)
    return True


def list_orphans(
    backup_dir: pathlib.Path,
    configured_uuids: set[str],
    *,
    repository: str | None = None,
    size_cache: ChainSizeCache | None = None,
) -> list[dict[str, Any]]:
    """On-disk VM dirs in `backup_dir` whose uuid is in no cluster, enriched from
    meta.json. Each row is tagged with `repository` (which repo it lives in), so
    the same uuid orphaned in several repositories yields one row per repo."""
    orphans: list[dict[str, Any]] = []
    for uuid in vm_dirs(backup_dir):
        if uuid in configured_uuids:
            continue
        chains = list_chains(backup_dir, uuid, size_cache=size_cache)
        meta = read_meta(backup_dir, uuid) or {}
        orphans.append(
            {
                "uuid": uuid,
                "repository": repository,
                "name": meta.get("name"),
                "cluster": meta.get("cluster"),
                "deleted_at": meta.get("deleted_at"),
                "raw": bool(meta.get("raw", False)),
                "chains": len(chains),
                "points": sum(c["points"] for c in chains),
                "size_bytes": sum(c["size_bytes"] for c in chains),
                "newest": chains[0]["modified"] if chains else None,
                "oldest": _chain_start(chains[-1]).isoformat() if chains else None,
            }
        )
    orphans.sort(key=lambda o: o["newest"] or "", reverse=True)
    return orphans
