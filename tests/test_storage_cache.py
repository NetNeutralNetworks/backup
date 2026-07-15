"""StorageCache: background-refreshed per-VM storage snapshot + mtime cache."""

import asyncio
import os
import pathlib

from nc_backup import catalog
from nc_backup.config import AppConfig
from nc_backup.storage_cache import StorageCache


def _seed_chain(backup_dir, uuid, rotation, chain):
    d = pathlib.Path(backup_dir) / uuid / rotation / chain
    d.mkdir(parents=True)
    (d / "vda.full.data").write_bytes(b"x" * 20)
    return d


def _cfg(tmp_path):
    return AppConfig(
        repositories={"repositories": [{"name": "default", "dir": str(tmp_path / "b")}]},
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [{"uuid": "u-1", "type": "copy"}],
            }
        ],
    )


class _FakeJobs:
    """Minimal jobs stub exposing the events() async generator StorageCache uses."""

    def __init__(self):
        self._q: asyncio.Queue = asyncio.Queue()

    async def events(self):
        while True:
            yield await self._q.get()

    def emit(self, event):
        self._q.put_nowait(event)


# ---- ChainSizeCache --------------------------------------------------------


def test_chain_size_cache_reuses_unchanged_and_rewalks_changed():
    cache = catalog.ChainSizeCache()
    key = ("u", "r", "c")
    entry = {"size_bytes": 5}

    cache.begin()
    assert cache.get(key, 100.0) is None  # cold miss
    cache.put(key, 100.0, entry)

    cache.begin()
    assert cache.get(key, 100.0) is entry  # unchanged mtime -> same object reused

    cache.begin()
    assert cache.get(key, 200.0) is None  # changed mtime -> miss (re-walk)


def test_list_chains_skips_rewalk_when_dir_unchanged(tmp_path, monkeypatch):
    backup_dir = tmp_path / "b"
    _seed_chain(backup_dir, "u-1", "r", "c")
    cache = catalog.ChainSizeCache()

    walks = []
    real = catalog._scandir_files
    monkeypatch.setattr(
        catalog, "_scandir_files", lambda p: (walks.append(p), real(p))[1]
    )

    cache.begin()
    first = catalog.list_chains(backup_dir, "u-1", size_cache=cache)
    assert len(walks) == 1 and first[0]["size_bytes"] == 20

    cache.begin()
    catalog.list_chains(backup_dir, "u-1", size_cache=cache)
    assert len(walks) == 1  # dir unchanged -> served from cache, no re-stat

    # Bump the chain dir's mtime -> the next walk must re-stat it.
    chain_dir = backup_dir / "u-1" / "r" / "c"
    st = chain_dir.stat()
    os.utime(chain_dir, (st.st_atime, st.st_mtime + 10))
    cache.begin()
    catalog.list_chains(backup_dir, "u-1", size_cache=cache)
    assert len(walks) == 2


# ---- StorageCache ----------------------------------------------------------


def test_get_computes_cold_then_serves_cached(tmp_path):
    _seed_chain(tmp_path / "b", "u-1", "r", "c")
    cfg = _cfg(tmp_path)
    sc = StorageCache(lambda: cfg, _FakeJobs())

    async def scenario():
        computes = _count_computes(sc)
        snap = await sc.get()
        bucket = snap["repositories"][0]  # the single default repository
        assert bucket["name"] == "default"
        assert bucket["vms"][0]["uuid"] == "u-1"
        assert bucket["vms"][0]["used_bytes"] > 0 and snap["as_of"]
        again = await sc.get()  # cached
        assert again["as_of"] == snap["as_of"]
        assert computes() == 1  # only the cold walk ran

    asyncio.run(scenario())


def test_refresh_true_recomputes(tmp_path):
    _seed_chain(tmp_path / "b", "u-1", "r", "c")
    cfg = _cfg(tmp_path)
    sc = StorageCache(lambda: cfg, _FakeJobs())

    async def scenario():
        computes = _count_computes(sc)
        await sc.get()
        await sc.get(refresh=True)
        assert computes() == 2

    asyncio.run(scenario())


def test_finished_event_triggers_single_debounced_refresh(tmp_path):
    _seed_chain(tmp_path / "b", "u-1", "r", "c")
    cfg = _cfg(tmp_path)
    jobs = _FakeJobs()
    sc = StorageCache(lambda: cfg, jobs, debounce_seconds=0.02)

    async def scenario():
        computes = _count_computes(sc)
        sc.start()
        await asyncio.sleep(0.05)  # let the startup warm-up run
        base = computes()
        jobs.emit({"type": "job.started"})  # non-terminal -> ignored
        jobs.emit({"type": "job.finished"})
        jobs.emit({"type": "job.finished"})  # burst -> coalesced by the debounce
        await asyncio.sleep(0.1)
        await sc.stop()
        assert base >= 1  # warmed at startup
        assert computes() == base + 1  # the burst produced exactly one refresh

    asyncio.run(scenario())


def test_concurrent_refresh_coalesces_to_one_walk(tmp_path):
    """Callers that arrive together (before any walk acquires the lock) must
    share a single volume walk, not each run their own."""
    _seed_chain(tmp_path / "b", "u-1", "r", "c")
    cfg = _cfg(tmp_path)
    sc = StorageCache(lambda: cfg, _FakeJobs())

    async def scenario():
        computes = _count_computes(sc)
        await asyncio.gather(sc.refresh(), sc.refresh(), sc.refresh())
        assert computes() == 1  # three concurrent callers, one walk

    asyncio.run(scenario())


def _count_computes(sc):
    """Wrap sc._compute to count invocations; returns a getter for the count."""
    calls = 0
    real = sc._compute

    def counting():
        nonlocal calls
        calls += 1
        return real()

    sc._compute = counting
    return lambda: calls
