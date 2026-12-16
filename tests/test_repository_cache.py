"""RepositoryCache: background per-VM repository snapshot, projected over the
metrics store (sample recording, change-dedupe, restart rehydrate)."""

import asyncio
import os
import pathlib

from nc_backup.config import AppConfig
from nc_backup.metrics.store import MetricsStore
from nc_backup.repository import catalog, storage
from nc_backup.repository.cache import RepositoryCache


def _seed_chain(backup_dir, uuid, rotation, chain):
    d = pathlib.Path(backup_dir) / uuid / rotation / chain
    d.mkdir(parents=True)
    (d / "vda.full.data").write_bytes(b"x" * 20)
    return d


def _cfg(tmp_path):
    return AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [
                    {"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "copy"}
                ],
            }
        ],
    )


class _FakeJobs:
    """Minimal jobs stub exposing the events() async generator the cache uses."""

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
    key = ("00000000-0000-0000-0000-000000000000", "r", "c")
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
    _seed_chain(backup_dir, "a1a1a1a1-1111-1111-1111-111111111111", "r", "c")
    cache = catalog.ChainSizeCache()

    walks = []
    real = catalog._scandir_files
    monkeypatch.setattr(
        catalog, "_scandir_files", lambda p: (walks.append(p), real(p))[1]
    )

    cache.begin()
    first = catalog.list_chains(
        backup_dir, "a1a1a1a1-1111-1111-1111-111111111111", size_cache=cache
    )
    assert len(walks) == 1 and first[0]["size_bytes"] == 20

    cache.begin()
    catalog.list_chains(
        backup_dir, "a1a1a1a1-1111-1111-1111-111111111111", size_cache=cache
    )
    assert len(walks) == 1  # dir unchanged -> served from cache, no re-stat

    chain_dir = backup_dir / "a1a1a1a1-1111-1111-1111-111111111111" / "r" / "c"
    st = chain_dir.stat()
    os.utime(chain_dir, (st.st_atime, st.st_mtime + 10))
    cache.begin()
    catalog.list_chains(
        backup_dir, "a1a1a1a1-1111-1111-1111-111111111111", size_cache=cache
    )
    assert len(walks) == 2


# ---- RepositoryCache -------------------------------------------------------


def test_get_computes_cold_then_serves_cached(tmp_path):
    _seed_chain(tmp_path / "b", "a1a1a1a1-1111-1111-1111-111111111111", "r", "c")
    cfg = _cfg(tmp_path)
    sc = RepositoryCache(lambda: cfg, _FakeJobs())

    async def scenario():
        computes = _count_computes(sc)
        snap = await sc.get()
        bucket = snap["repositories"][0]
        assert bucket["name"] == "default"
        assert bucket["vms"][0]["uuid"] == "a1a1a1a1-1111-1111-1111-111111111111"
        assert bucket["vms"][0]["used_bytes"] > 0 and snap["as_of"]
        again = await sc.get()
        assert again["as_of"] == snap["as_of"]
        assert computes() == 1  # only the cold walk ran

    asyncio.run(scenario())


def test_refresh_true_recomputes(tmp_path):
    _seed_chain(tmp_path / "b", "a1a1a1a1-1111-1111-1111-111111111111", "r", "c")
    cfg = _cfg(tmp_path)
    sc = RepositoryCache(lambda: cfg, _FakeJobs())

    async def scenario():
        computes = _count_computes(sc)
        await sc.get()
        await sc.get(refresh=True)
        assert computes() == 2

    asyncio.run(scenario())


def test_finished_event_triggers_single_debounced_refresh(tmp_path):
    _seed_chain(tmp_path / "b", "a1a1a1a1-1111-1111-1111-111111111111", "r", "c")
    cfg = _cfg(tmp_path)
    jobs = _FakeJobs()
    sc = RepositoryCache(lambda: cfg, jobs, debounce_seconds=0.02)

    async def scenario():
        computes = _count_computes(sc)
        sc.start()
        await asyncio.sleep(0.05)
        base = computes()
        jobs.emit({"type": "job.started"})  # non-terminal -> ignored
        jobs.emit({"type": "job.finished"})
        jobs.emit({"type": "job.finished"})  # burst -> coalesced
        await asyncio.sleep(0.1)
        await sc.stop()
        assert base >= 1
        assert computes() == base + 1

    asyncio.run(scenario())


def test_concurrent_refresh_coalesces_to_one_walk(tmp_path):
    _seed_chain(tmp_path / "b", "a1a1a1a1-1111-1111-1111-111111111111", "r", "c")
    cfg = _cfg(tmp_path)
    sc = RepositoryCache(lambda: cfg, _FakeJobs())

    async def scenario():
        # Hold the first compute open until every refresh() has captured its
        # `before` snapshot, so the calls genuinely overlap — the event loop
        # may otherwise run a tiny walk to completion before the next refresh
        # task even starts (making the "coalesce" premise vacuous).
        import threading

        started = threading.Event()
        computes = _count_computes(sc)
        real = sc._compute_and_record
        sc._compute_and_record = lambda: (started.wait(5), real())[1]
        refreshes = asyncio.gather(sc.refresh(), sc.refresh(), sc.refresh())
        await asyncio.sleep(0.05)  # let all three capture `before`
        started.set()
        await refreshes
        assert computes() == 1

    asyncio.run(scenario())


def test_refresh_records_deduped_samples(tmp_path):
    _seed_chain(tmp_path / "b", "a1a1a1a1-1111-1111-1111-111111111111", "r", "c")
    cfg = _cfg(tmp_path)
    store = MetricsStore(tmp_path / "m.db")
    sc = RepositoryCache(lambda: cfg, _FakeJobs(), metrics=lambda: store)

    async def scenario():
        await sc.get()  # first walk -> one per-VM row
        vm_rows = store.vm_repository_series("a1a1a1a1-1111-1111-1111-111111111111")
        assert len(vm_rows) == 1 and vm_rows[0]["used_bytes"] == 20
        assert store.latest_repository()[0]["repository"] == "default"
        await sc.get(refresh=True)  # unchanged usage -> deduped, no new row
        assert (
            len(store.vm_repository_series("a1a1a1a1-1111-1111-1111-111111111111")) == 1
        )

    asyncio.run(scenario())


def test_rehydrates_from_store_without_walking(tmp_path):
    _seed_chain(tmp_path / "b", "a1a1a1a1-1111-1111-1111-111111111111", "r", "c")
    cfg = _cfg(tmp_path)
    store = MetricsStore(tmp_path / "m.db")

    async def scenario():
        warm = RepositoryCache(lambda: cfg, _FakeJobs(), metrics=lambda: store)
        await warm.get()  # records a generation

        cold = RepositoryCache(lambda: cfg, _FakeJobs(), metrics=lambda: store)
        computes = _count_computes(cold)
        snap = await cold.get()  # should rehydrate from the store, no walk
        assert computes() == 0
        assert (
            snap["repositories"][0]["vms"][0]["uuid"]
            == "a1a1a1a1-1111-1111-1111-111111111111"
        )
        assert snap["repositories"][0]["vms"][0]["used_bytes"] == 20

    asyncio.run(scenario())


def _count_computes(sc):
    """Wrap sc._compute_and_record to count invocations; returns a count getter."""
    calls = 0
    real = sc._compute_and_record

    def counting():
        nonlocal calls
        calls += 1
        return real()

    sc._compute_and_record = counting
    return lambda: calls


# ---- chain_stats write-through, reconcile, restart seeding -------------------


def test_walk_writes_chain_stats_and_reconciles(tmp_path):
    cfg = _cfg(tmp_path)
    store = MetricsStore(tmp_path / "m.db")
    chain_dir = _seed_chain(
        tmp_path / "b",
        "a1a1a1a1-1111-1111-1111-111111111111",
        "20260101_000000",
        "20260101_000000",
    )
    cache = RepositoryCache(lambda: cfg, _FakeJobs(), metrics=lambda: store)

    asyncio.run(cache.refresh())
    rows, _ = store.chain_stats(uuid="a1a1a1a1-1111-1111-1111-111111111111")
    assert len(rows) == 1
    assert rows[0]["size_bytes"] == 20 and rows[0]["repository"] == "default"
    assert rows[0]["mtime"] == chain_dir.stat().st_mtime

    # Deleting the chain on disk drops its row on the next walk (reconcile).
    catalog.delete_chain(
        tmp_path / "b",
        "a1a1a1a1-1111-1111-1111-111111111111",
        "20260101_000000",
        "20260101_000000",
    )
    asyncio.run(cache.refresh())
    assert store.chain_stats(uuid="a1a1a1a1-1111-1111-1111-111111111111") == ([], False)


def test_restart_seeds_chain_cache_from_store(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    store = MetricsStore(tmp_path / "m.db")
    chain_dir = _seed_chain(
        tmp_path / "b",
        "a1a1a1a1-1111-1111-1111-111111111111",
        "20260101_000000",
        "20260101_000000",
    )
    first = RepositoryCache(lambda: cfg, _FakeJobs(), metrics=lambda: store)
    asyncio.run(first.refresh())

    # A fresh instance (restart): rehydrate seeds the mtime-keyed cache from
    # chain_stats, so the next walk re-stats nothing for the unchanged chain.
    second = RepositoryCache(lambda: cfg, _FakeJobs(), metrics=lambda: store)
    second._rehydrate()
    calls = []
    real = catalog._scandir_files
    monkeypatch.setattr(catalog, "_scandir_files", lambda p: calls.append(p) or real(p))
    asyncio.run(second.refresh())
    assert calls == []  # cache hit — no per-file stat walk for the chain

    # Touching the chain (mtime change) forces a real re-list.
    (chain_dir / "vda.inc.virtnbdbackup.1.data").write_bytes(b"y" * 5)
    os.utime(chain_dir, (chain_dir.stat().st_atime, chain_dir.stat().st_mtime + 5))
    asyncio.run(second.refresh())
    assert calls  # walked the changed chain
    assert (
        store.chain_stats(uuid="a1a1a1a1-1111-1111-1111-111111111111")[0][0][
            "size_bytes"
        ]
        == 25
    )


def test_walk_records_oldest_per_vm(tmp_path):
    cfg = _cfg(tmp_path)
    store = MetricsStore(tmp_path / "m.db")
    _seed_chain(
        tmp_path / "b",
        "a1a1a1a1-1111-1111-1111-111111111111",
        "20260101_000000",
        "20260101_000000",
    )
    _seed_chain(
        tmp_path / "b",
        "a1a1a1a1-1111-1111-1111-111111111111",
        "20260301_000000",
        "20260301_000000",
    )
    cache = RepositoryCache(lambda: cfg, _FakeJobs(), metrics=lambda: store)
    asyncio.run(cache.refresh())
    snap = asyncio.run(cache.get())
    vm = snap["repositories"][0]["vms"][0]
    assert vm["oldest"] == "2026-01-01T00:00:00+00:00"
    # Recorded on the sample row too (survives restart via latest_breakdown).
    assert (
        store.latest_breakdown()["repositories"][0]["vms"][0]["oldest"] == vm["oldest"]
    )


def test_refresh_publishes_repository_event_on_change(tmp_path, monkeypatch):
    _seed_chain(tmp_path / "b", "a1a1a1a1-1111-1111-1111-111111111111", "r", "c")
    cfg = _cfg(tmp_path)
    store = MetricsStore(tmp_path / "m.db")
    # Pin volume usage so the repo-total row doesn't drift between walks (the
    # live filesystem changes by a few KB otherwise), making dedupe deterministic.
    monkeypatch.setattr(
        storage,
        "volume_usage",
        lambda d: {
            "used_bytes": 1000,
            "total_bytes": 5000,
            "free_bytes": 4000,
        },
    )
    published = []

    class _Bus:
        def publish(self, kind, data):
            published.append((kind, data))

    sc = RepositoryCache(lambda: cfg, _FakeJobs(), metrics=lambda: store, bus=_Bus())

    async def scenario():
        await sc.refresh()  # first walk: rows changed -> one event
        await sc.refresh()  # unchanged usage: deduped -> no event

    asyncio.run(scenario())
    assert len(published) == 1
    kind, data = published[0]
    assert kind == "repository" and data["rows"]
    assert any(
        r["uuid"] == "a1a1a1a1-1111-1111-1111-111111111111" for r in data["rows"]
    )
