import datetime
import os
import subprocess

from nc_backup.repository import catalog

UTC = datetime.UTC


def _seed(
    tmp_path, uuid, rotation, chain, files=("vda.full.data", "vmconfig.full.xml")
):
    d = tmp_path / uuid / rotation / chain
    d.mkdir(parents=True)
    for f in files:
        (d / f).write_bytes(b"x" * 10)
    return d


def test_restore_points_full_plus_increments():
    # Two disks; a full + two increments → checkpoint tokens 0..2, deduped.
    names = [
        "vda.full.data",
        "vdb.full.data",
        "vda.inc.virtnbdbackup.1.data",
        "vdb.inc.virtnbdbackup.1.data",
        "vda.inc.virtnbdbackup.2.data",
        "vdb.inc.virtnbdbackup.2.data",
        "vmconfig.virtnbdbackup.2.xml",  # non-.data ignored
    ]
    assert catalog._points_from_matches(catalog._parse_data_files(names)) == [
        "virtnbdbackup.0",
        "virtnbdbackup.1",
        "virtnbdbackup.2",
    ]


def test_chain_disks_from_data_files():
    names = [
        "vda.full.data",
        "vdb.full.data",
        "vda.inc.virtnbdbackup.1.data",
        "vdb.inc.virtnbdbackup.1.data",
        "vmconfig.full.xml",  # non-.data ignored
    ]
    assert catalog.chain_disks(names) == ["vda", "vdb"]


def test_chain_data_files_ordered_and_point_in_time(tmp_path):
    _seed(
        tmp_path,
        "u1",
        "r",
        "c",
        files=(
            "vda.full.data",
            "vdb.full.data",
            "vda.inc.virtnbdbackup.1.data",
            "vda.inc.virtnbdbackup.2.data",
        ),
    )

    def names(until):
        return [
            p.name
            for p in catalog.chain_data_files(
                tmp_path, "u1", "r", "c", "vda", until=until
            )
        ]

    # Whole chain (latest): base first, then increments in checkpoint order.
    assert names(None) == [
        "vda.full.data",
        "vda.inc.virtnbdbackup.1.data",
        "vda.inc.virtnbdbackup.2.data",
    ]
    # Point-in-time truncates increments past the selected checkpoint.
    assert names("virtnbdbackup.1") == ["vda.full.data", "vda.inc.virtnbdbackup.1.data"]
    # The base restore point (…​.0) maps the full alone.
    assert names("virtnbdbackup.0") == ["vda.full.data"]
    # Only the requested disk's files are included.
    assert names(None)[0].startswith("vda")


def test_chain_data_files_copy_base_and_missing(tmp_path):
    _seed(tmp_path, "u2", "r", "c", files=("vda.copy.data",))
    assert [
        p.name for p in catalog.chain_data_files(tmp_path, "u2", "r", "c", "vda")
    ] == ["vda.copy.data"]
    assert (
        catalog.chain_data_files(tmp_path, "u2", "r", "c", "vdz") == []
    )  # no such disk


def test_restore_points_single_backup_has_none():
    # A full-only chain (or copy) has no intermediate point to pick.
    assert (
        catalog._points_from_matches(
            catalog._parse_data_files(["vda.full.data", "vmconfig.full.xml"])
        )
        == []
    )
    assert (
        catalog._points_from_matches(catalog._parse_data_files(["vda.copy.data"])) == []
    )


def test_restore_points_in_chain_detail_and_list(tmp_path):
    _seed(
        tmp_path,
        "u1",
        "20240701_000000",
        "20240701_000000",
        files=(
            "vda.full.data",
            "vda.inc.virtnbdbackup.1.data",
            "vda.inc.virtnbdbackup.2.data",
        ),
    )
    points = ["virtnbdbackup.0", "virtnbdbackup.1", "virtnbdbackup.2"]
    assert (
        catalog.restore_points(tmp_path, "u1", "20240701_000000", "20240701_000000")
        == points
    )
    chains = catalog.list_chains(tmp_path, "u1")
    assert chains[0]["restore_points"] == points
    assert chains[0]["disks"] == ["vda"]
    detail = catalog.chain_detail(
        tmp_path, "u1", "20240701_000000", "20240701_000000", restore_command="true"
    )
    assert detail["restore_points"] == points
    assert detail["disks"] == ["vda"]


def test_restore_point_times_map_to_checkpoint_mtimes(tmp_path):
    d = _seed(
        tmp_path,
        "u1",
        "20240701_000000",
        "20240701_000000",
        files=(
            "vda.full.data",
            "vdb.full.data",
            "vda.inc.virtnbdbackup.1.data",
            "vdb.inc.virtnbdbackup.1.data",
            "vda.inc.virtnbdbackup.2.data",
            "vdb.inc.virtnbdbackup.2.data",
        ),
    )
    # Distinct mtimes per checkpoint; across a point's two disks the NEWEST wins.
    stamps = {
        "vda.full.data": 1_700_000_000,
        "vdb.full.data": 1_700_000_005,  # base point → max(=005)
        "vda.inc.virtnbdbackup.1.data": 1_700_000_100,
        "vdb.inc.virtnbdbackup.1.data": 1_700_000_090,  # point 1 → max(=100)
        "vda.inc.virtnbdbackup.2.data": 1_700_000_200,
        "vdb.inc.virtnbdbackup.2.data": 1_700_000_200,
    }
    for name, mtime in stamps.items():
        os.utime(d / name, (mtime, mtime))

    expected = {
        "virtnbdbackup.0": catalog._iso(1_700_000_005),
        "virtnbdbackup.1": catalog._iso(1_700_000_100),
        "virtnbdbackup.2": catalog._iso(1_700_000_200),
    }
    chains = catalog.list_chains(tmp_path, "u1")
    assert chains[0]["restore_point_times"] == expected
    detail = catalog.chain_detail(
        tmp_path, "u1", "20240701_000000", "20240701_000000", restore_command="true"
    )
    assert detail["restore_point_times"] == expected


def test_restore_point_times_empty_for_single_backup(tmp_path):
    # No increments → no intermediate point to date (mirrors restore_points == []).
    _seed(tmp_path, "u1", "r", "c", files=("vda.full.data",))
    chains = catalog.list_chains(tmp_path, "u1")
    assert chains[0]["restore_points"] == []
    assert chains[0]["restore_point_times"] == {}


def test_list_chains_newest_first_skips_reserved(tmp_path):
    _seed(tmp_path, "u1", "20240701_000000", "20240701_000000")
    _seed(
        tmp_path,
        "u1",
        "20240701_000000",
        "20240715_120000",
        files=("vda.full.data", "vda.inc.c1.data"),
    )
    (tmp_path / "u1" / "checkpoints").mkdir()  # reserved — ignored
    (tmp_path / "u1" / "logs").mkdir()

    chains = catalog.list_chains(tmp_path, "u1")
    assert [c["chain"] for c in chains] == ["20240715_120000", "20240701_000000"]
    assert chains[0]["points"] == 2  # full + one increment → 2 restore points
    assert chains[0]["size_bytes"] > 0


def test_list_chains_points_independent_of_disk_count(tmp_path):
    # Two disks, full + two increments: 3 restore points, not 6 .data files.
    _seed(
        tmp_path,
        "u1",
        "20240701_000000",
        "20240701_000000",
        files=(
            "vda.full.data",
            "vdb.full.data",
            "vda.inc.virtnbdbackup.1.data",
            "vdb.inc.virtnbdbackup.1.data",
            "vda.inc.virtnbdbackup.2.data",
            "vdb.inc.virtnbdbackup.2.data",
        ),
    )
    chains = catalog.list_chains(tmp_path, "u1")
    assert chains[0]["disks"] == ["vda", "vdb"]
    assert chains[0]["points"] == 3


def test_list_chains_single_full_is_one_point(tmp_path):
    # A lone full is one restore point, though it has no intermediate checkpoint.
    _seed(tmp_path, "u1", "r", "c", files=("vda.full.data", "vdb.full.data"))
    chains = catalog.list_chains(tmp_path, "u1")
    assert chains[0]["restore_points"] == []  # no --until token to pick
    assert chains[0]["points"] == 1


def test_list_chains_absent_vm(tmp_path):
    assert catalog.list_chains(tmp_path, "nope") == []


def test_chain_detail_with_dump(tmp_path):
    _seed(tmp_path, "u1", "r", "c")

    def runner(argv):
        assert argv[-2:] == ["-o", "dump"] and "--json" in argv
        return subprocess.CompletedProcess(
            argv, 0, stdout='[{"diskName": "vda", "dataSize": 1}]', stderr=""
        )

    detail = catalog.chain_detail(tmp_path, "u1", "r", "c", runner=runner)
    assert detail["dump"] == [{"diskName": "vda", "dataSize": 1}]
    assert any(f["name"] == "vda.full.data" for f in detail["files"])


def test_chain_detail_missing(tmp_path):
    assert catalog.chain_detail(tmp_path, "u1", "r", "c") is None


def test_delete_chain_removes_and_prunes_empty_period(tmp_path):
    _seed(tmp_path, "u1", "r", "c")
    assert catalog.delete_chain(tmp_path, "u1", "r", "c") is True
    assert not (tmp_path / "u1" / "r" / "c").exists()
    assert not (tmp_path / "u1" / "r").exists()  # empty period pruned
    assert catalog.delete_chain(tmp_path, "u1", "r", "c") is False  # already gone


def test_vm_report_single_walk_summary(tmp_path):
    _seed(tmp_path, "u1", "r", "c1")
    _seed(tmp_path, "u1", "r", "c2")
    # Reserved dirs count toward used bytes but are not chains.
    ckpt = tmp_path / "u1" / "checkpoints"
    ckpt.mkdir()
    (ckpt / "cp").write_bytes(b"x" * 7)
    report = catalog.vm_report(tmp_path, "u1")
    assert report["chains"] == 2
    assert report["points"] == 2
    chain_bytes = sum(c["size_bytes"] for c in catalog.list_chains(tmp_path, "u1"))
    assert report["used_bytes"] == chain_bytes + 7
    assert report["newest"] is not None


# ---- retention --------------------------------------------------------------


def test_retention_rotations_keeps_newest_n(tmp_path):
    for name in ("20240101_000000", "20240201_000000", "20240301_000000"):
        _seed(tmp_path, "u1", "r", name)
    victims = catalog.apply_retention_all([("r", tmp_path)], "u1", 2, "rotations")
    assert [v["chain"] for v in victims] == ["20240101_000000"]
    assert [c["chain"] for c in catalog.list_chains(tmp_path, "u1")] == [
        "20240301_000000",
        "20240201_000000",
    ]


def test_retention_age_units_and_dry_run(tmp_path):
    now = datetime.datetime(2024, 7, 15, tzinfo=UTC)
    _seed(tmp_path, "u1", "r", "20240101_000000")  # ~6.5 months old
    _seed(tmp_path, "u1", "r", "20240710_000000")  # 5 days old

    # dry run: reports the victim, deletes nothing
    victims = catalog.apply_retention_all(
        [("r", tmp_path)], "u1", 2, "months", now=now, delete=False
    )
    assert [v["chain"] for v in victims] == ["20240101_000000"]
    assert len(catalog.list_chains(tmp_path, "u1")) == 2

    # days unit: both chains are older than 3 days, but the newest functional
    # chain always survives
    victims = catalog.apply_retention_all([("r", tmp_path)], "u1", 3, "days", now=now)
    assert [v["chain"] for v in victims] == ["20240101_000000"]
    assert [c["chain"] for c in catalog.list_chains(tmp_path, "u1")] == [
        "20240710_000000"
    ]


def test_retention_never_deletes_newest_functional(tmp_path):
    # ancient but functional chain; newer chain that never completed a backup
    _seed(tmp_path, "u1", "r", "20200101_000000")
    _seed(tmp_path, "u1", "r", "20240701_000000", files=("backup.full.log",))
    now = datetime.datetime(2024, 7, 15, tzinfo=UTC)
    victims = catalog.apply_retention_all([("r", tmp_path)], "u1", 1, "days", now=now)
    # the broken newer chain goes; the only restorable backup stays, however old
    assert [v["chain"] for v in victims] == ["20240701_000000"]
    assert [c["chain"] for c in catalog.list_chains(tmp_path, "u1")] == [
        "20200101_000000"
    ]


def test_retention_mtime_fallback_for_odd_chain_names(tmp_path):
    odd = _seed(tmp_path, "u1", "r", "not-a-timestamp", files=("backup.full.log",))
    _seed(tmp_path, "u1", "r", "20240714_000000")
    ancient = datetime.datetime(2020, 1, 1, tzinfo=UTC).timestamp()
    os.utime(odd, (ancient, ancient))
    now = datetime.datetime(2024, 7, 15, tzinfo=UTC)
    victims = catalog.apply_retention_all([("r", tmp_path)], "u1", 6, "months", now=now)
    assert [v["chain"] for v in victims] == ["not-a-timestamp"]


# ---- orphans ----------------------------------------------------------------


def test_vm_dirs_skips_non_uuid_dirs_and_files(tmp_path):
    vm = "11111111-1111-1111-1111-111111111111"
    _seed(tmp_path, vm, "r", "c")
    (tmp_path / "state").mkdir()  # job DB dir
    (tmp_path / "logs").mkdir()  # job log dir (repo doubling as state dir)
    (tmp_path / "stray.txt").write_text("x")
    assert catalog.vm_dirs(tmp_path) == [vm]
    assert catalog.vm_dirs(tmp_path / "missing") == []


def test_trim_to_newest_chain(tmp_path):
    _seed(tmp_path, "u1", "20240601_000000", "20240601_000000")
    _seed(tmp_path, "u1", "20240701_000000", "20240701_000000")
    _seed(tmp_path, "u1", "20240701_000000", "20240715_120000")
    assert catalog.trim_to_newest_chain(tmp_path, "u1") == 2
    chains = catalog.list_chains(tmp_path, "u1")
    assert [(c["rotation"], c["chain"]) for c in chains] == [
        ("20240701_000000", "20240715_120000")
    ]
    # no-op when nothing (or only one chain) is left
    assert catalog.trim_to_newest_chain(tmp_path, "u1") == 0
    assert catalog.trim_to_newest_chain(tmp_path, "absent") == 0


def test_trim_keeps_newest_functional_chain_not_a_broken_newer_one(tmp_path):
    # older, good chain (has a completed .data file)
    _seed(tmp_path, "u1", "20240601_000000", "20240601_000000")
    # newer chain dir from a run that never completed a backup — no .data
    _seed(
        tmp_path, "u1", "20240701_000000", "20240701_000000", files=("backup.full.log",)
    )
    assert catalog.trim_to_newest_chain(tmp_path, "u1") == 1
    chains = catalog.list_chains(tmp_path, "u1")
    assert [(c["rotation"], c["chain"]) for c in chains] == [
        ("20240601_000000", "20240601_000000")  # the functional one survived
    ]
    assert chains[0]["points"] > 0


def test_trim_deletes_everything_when_no_chain_is_functional(tmp_path):
    _seed(tmp_path, "u1", "r1", "c1", files=("backup.full.log",))
    _seed(tmp_path, "u1", "r2", "c2", files=("junk.tmp",))
    assert catalog.trim_to_newest_chain(tmp_path, "u1") == 2
    assert catalog.list_chains(tmp_path, "u1") == []


def test_write_meta_merge_and_self_heal(tmp_path):
    # No dir → no-op (nothing on disk means no orphan).
    catalog.write_meta(
        tmp_path, "u1", name="vm1", cluster="c1", raw=False, deleted_at=None
    )
    assert catalog.read_meta(tmp_path, "u1") is None

    _seed(tmp_path, "u1", "r", "c")
    # A successful-backup write: identity recorded, not marked deleted.
    catalog.write_meta(
        tmp_path, "u1", name="vm1", cluster="c1", raw=True, deleted_at=None
    )
    meta = catalog.read_meta(tmp_path, "u1")
    assert meta["name"] == "vm1" and meta["cluster"] == "c1" and meta["raw"] is True
    assert meta["deleted_at"] is None
    # meta.json (a file) must not confuse the chain listing.
    assert len(catalog.list_chains(tmp_path, "u1")) == 1

    # A later update with name/cluster=None must not clobber the known values.
    catalog.write_meta(
        tmp_path, "u1", name=None, cluster=None, raw=False, deleted_at=None
    )
    meta = catalog.read_meta(tmp_path, "u1")
    assert meta["name"] == "vm1" and meta["cluster"] == "c1" and meta["raw"] is False

    # Corrupt meta reads as None, then self-heals on the next write.
    (tmp_path / "u1" / "meta.json").write_text("{not json")
    assert catalog.read_meta(tmp_path, "u1") is None
    catalog.write_meta(
        tmp_path, "u1", name="vm2", cluster="c2", raw=False, deleted_at=None
    )
    meta = catalog.read_meta(tmp_path, "u1")
    assert meta["name"] == "vm2" and meta["cluster"] == "c2"

    # A delete-path write persists the supplied deleted_at stamp.
    catalog.write_meta(
        tmp_path,
        "u1",
        name="vm2",
        cluster="c2",
        raw=False,
        deleted_at="2024-01-02T00:00:00+00:00",
    )
    assert (
        catalog.read_meta(tmp_path, "u1")["deleted_at"] == "2024-01-02T00:00:00+00:00"
    )


def test_delete_vm_dir(tmp_path):
    _seed(tmp_path, "u1", "r", "c")
    (tmp_path / "state").mkdir()
    assert catalog.delete_vm_dir(tmp_path, "state") is False  # reserved
    assert catalog.delete_vm_dir(tmp_path, "u1") is True
    assert not (tmp_path / "u1").exists()
    assert catalog.delete_vm_dir(tmp_path, "u1") is False  # already gone


def test_list_orphans_excludes_configured_and_uses_meta(tmp_path):
    configured = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    orphan1 = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    orphan2 = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    _seed(tmp_path, configured, "r", "c")
    _seed(tmp_path, orphan1, "r", "c1")
    _seed(tmp_path, orphan1, "r", "c2")
    catalog.write_meta(
        tmp_path,
        orphan1,
        name="oldvm",
        cluster="c1",
        raw=False,
        deleted_at="2024-01-01T00:00:00+00:00",
    )
    _seed(tmp_path, orphan2, "r", "c")  # no meta — bare uuid
    (tmp_path / "state").mkdir()
    (tmp_path / "logs").mkdir()  # non-uuid dir — never an orphan

    orphans = catalog.list_orphans(tmp_path, {configured})
    assert {o["uuid"] for o in orphans} == {orphan1, orphan2}
    one = next(o for o in orphans if o["uuid"] == orphan1)
    assert one["name"] == "oldvm" and one["cluster"] == "c1"
    assert one["chains"] == 2 and one["size_bytes"] > 0 and one["newest"]
    two = next(o for o in orphans if o["uuid"] == orphan2)
    assert two["name"] is None and two["deleted_at"] is None


# ---- path-traversal hardening (uuid/rotation/chain come from API/CLI) --------


def test_delete_vm_dir_rejects_unsafe_uuid(tmp_path):
    backup_dir = tmp_path / "b"
    backup_dir.mkdir()
    sibling = tmp_path / "keepme"
    sibling.mkdir()
    (sibling / "important").write_text("x")
    for bad in ("..", "/etc", "a/b", ".", ""):
        assert catalog.delete_vm_dir(backup_dir, bad) is False
    assert catalog.delete_vm_dir(backup_dir, "state") is False  # reserved
    assert sibling.exists()  # nothing outside the backup dir was touched


def test_delete_chain_rejects_unsafe_components(tmp_path):
    backup_dir = tmp_path / "b"
    _seed(backup_dir, "u1", "r1", "c1")
    assert catalog.delete_chain(backup_dir, "..", "r1", "c1") is False
    assert catalog.delete_chain(backup_dir, "u1", "..", "c1") is False
    assert catalog.delete_chain(backup_dir, "u1", "r1", "..") is False
    # the legit chain is untouched and still deletable
    assert catalog.delete_chain(backup_dir, "u1", "r1", "c1") is True


def test_reads_reject_unsafe_components(tmp_path):
    backup_dir = tmp_path / "b"
    assert catalog.list_chains(backup_dir, "..") == []
    assert catalog.chain_detail(backup_dir, "..", "r", "c") is None
    assert catalog.restore_points(backup_dir, "u1", "..", "c") == []
    assert catalog.chain_data_files(backup_dir, "u1", "r", "..", "vda") == []


# ---- cross-repository aggregation + retention -------------------------------


def test_list_chains_all_tags_repository_and_sorts(tmp_path):
    a, b = tmp_path / "A", tmp_path / "B"
    _seed(a, "u1", "r", "20240101_000000")
    _seed(b, "u1", "r", "20240201_000000")
    chains = catalog.list_chains_all([("A", a), ("B", b)], "u1")
    # newest-first across repos, each tagged with its repository
    assert [(c["repository"], c["chain"]) for c in chains] == [
        ("B", "20240201_000000"),
        ("A", "20240101_000000"),
    ]


def test_retention_all_keeps_overall_newest_functional(tmp_path):
    a, b = tmp_path / "A", tmp_path / "B"
    _seed(a, "u1", "r", "20240101_000000")  # older, in A
    _seed(b, "u1", "r", "20240201_000000")  # newest functional, in B
    repos = [("A", a), ("B", b)]
    victims = catalog.apply_retention_all(repos, "u1", 1, "rotations")  # keep newest 1
    assert {(v["repository"], v["chain"]) for v in victims} == {
        ("A", "20240101_000000")
    }
    assert not (
        a / "u1" / "r" / "20240101_000000"
    ).exists()  # older pruned across repos
    assert (b / "u1" / "r" / "20240201_000000").exists()  # newest functional kept


# ---- dump parsing + stored bytes (authoritative sizes) -----------------------


def test_parse_dump_stats_sums_data_sizes():
    dump = [
        {
            "checkpointName": "virtnbdbackup.0",
            "dataSize": 100,
            "diskName": "vda",
            "incremental": False,
            "virtualSize": 1000,
        },
        {
            "checkpointName": "virtnbdbackup.1",
            "dataSize": 40,
            "diskName": "vda",
            "incremental": True,
            "virtualSize": 1000,
        },
        {"dataSize": 60, "diskName": "vdb", "virtualSize": 500},
    ]
    stats = catalog.parse_dump_stats(dump)
    assert stats == {"logical_bytes": 200, "virtual_bytes": 1500}


def test_parse_dump_stats_without_usable_records():
    # Nothing usable → None (never a fabricated zero).
    assert catalog.parse_dump_stats([{"diskName": "vda"}]) is None  # no dataSize
    assert catalog.parse_dump_stats([{"dataSize": "10", "diskName": "vda"}]) is None
    assert catalog.parse_dump_stats([]) is None
    assert catalog.parse_dump_stats(None) is None


def test_parse_dump_reads_the_json_array():
    assert catalog.parse_dump('[\n {"dataSize": 10, "diskName": "vda"}\n]') == [
        {"dataSize": 10, "diskName": "vda"}
    ]
    assert catalog.parse_dump("[]") == []
    # Anything but an array of objects → None.
    for bad in (None, "", "not json", '{"dataSize": 1}', "[1, 2]", '[{"a": 1}'):
        assert catalog.parse_dump(bad) is None


def test_chain_meta_roundtrip_and_absent(tmp_path):
    d = _seed(tmp_path, "u1", "r", "c")
    assert catalog.read_chain_meta(d) is None  # unmarked chain
    assert catalog.chain_is_compressed(d) is None

    catalog.write_chain_meta(d, compress=True, compress_level=12)
    meta = catalog.read_chain_meta(d)
    assert meta == {"engine": "virtnbd", "compress": True, "compress_level": 12}
    assert catalog.chain_is_compressed(d) is True

    catalog.write_chain_meta(d, compress=False, compress_level=None)
    assert catalog.chain_is_compressed(d) is False

    # A missing chain dir is a no-op (best-effort), not an error.
    catalog.write_chain_meta(tmp_path / "missing", compress=True, compress_level=None)
    assert catalog.chain_is_compressed(tmp_path / "missing") is None


def test_chain_meta_corrupt_reads_as_unknown(tmp_path):
    d = _seed(tmp_path, "u1", "r", "c")
    (d / catalog._CHAIN_META).write_text("{not json")
    assert catalog.read_chain_meta(d) is None
    assert catalog.chain_is_compressed(d) is None


def test_chain_meta_excluded_from_chain_listing_and_parsing(tmp_path):
    d = _seed(tmp_path, "u1", "r", "c")
    catalog.write_chain_meta(d, compress=True, compress_level=None)
    # The marker is a non-.data file: ignored by disk/restore-point parsing…
    names = [f.name for f in d.iterdir()]
    assert catalog.chain_disks(names) == ["vda"]
    # …counts for zero stored bytes…
    assert catalog.chain_stored_bytes(d) == 10  # only the one .data file
    # …and never appears in the user-facing chain detail file listing.
    detail = catalog.chain_detail(
        tmp_path,
        "u1",
        "r",
        "c",
        runner=lambda argv: subprocess.CompletedProcess(argv, 1, "", ""),
    )
    assert all(f["name"] != catalog._CHAIN_META for f in detail["files"])


def test_chain_stored_bytes_counts_only_data_files(tmp_path):
    d = _seed(
        tmp_path,
        "u1",
        "r",
        "c",
        files=(
            "vda.full.data",
            "vda.inc.virtnbdbackup.1.data",
            "vmconfig.full.xml",
            "vda.full.data.chksum",
        ),
    )
    # Two 10-byte .data files; the xml and chksum don't count.
    assert catalog.chain_stored_bytes(d) == 20
    empty = tmp_path / "u1" / "r2" / "c2"
    empty.mkdir(parents=True)
    assert catalog.chain_stored_bytes(empty) is None
    assert catalog.chain_stored_bytes(tmp_path / "missing") is None


def test_vm_report_includes_oldest_and_accepts_prelisted_chains(tmp_path):
    _seed(tmp_path, "u1", "20260101_000000", "20260101_000000")
    _seed(tmp_path, "u1", "20260301_000000", "20260301_000000")
    report = catalog.vm_report(tmp_path, "u1")
    assert report["chains"] == 2
    assert report["oldest"] == "2026-01-01T00:00:00+00:00"
    # Passing pre-listed chains skips the re-list and matches.
    chains = catalog.list_chains(tmp_path, "u1")
    assert catalog.vm_report(tmp_path, "u1", chains=chains) == report


def test_list_chains_entries_carry_mtime(tmp_path):
    d = _seed(tmp_path, "u1", "r", "c")
    entry = catalog.list_chains(tmp_path, "u1")[0]
    assert entry["mtime"] == d.stat().st_mtime


# ---- Ceph RBD chains ---------------------------------------------------------


def _rbd_diff(path, to_snap, from_snap=None, data=b"abcd"):
    import struct

    def name(tag, value):
        return tag + struct.pack("<I", len(value)) + value.encode()

    path.write_bytes(
        b"rbd diff v1\n"
        + (name(b"f", from_snap) if from_snap else b"")
        + name(b"t", to_snap)
        + b"s"
        + struct.pack("<Q", 4096)
        + b"w"
        + struct.pack("<QQ", 0, len(data))
        + data
        + b"e"
    )


def test_rbd_chain_is_listed_and_dumped_like_any_other(tmp_path):
    d = _seed(tmp_path, "u1", "r", "c", files=())
    _rbd_diff(d / "vda.full.data", "ncbackup-c-0")
    _rbd_diff(d / "vda.inc.ncbackup.1.data", "ncbackup-c-1", "ncbackup-c-0", b"xy")
    (d / "vda.inc.ncbackup.2.data").write_bytes(b"torn")  # unreadable: left out
    assert catalog.chain_engine(d) == "virtnbd"  # unmarked
    catalog.write_chain_meta(d, False, None, engine="rbd", disks={"vda": "p/i"})
    assert catalog.chain_engine(d) == "rbd"
    assert catalog.read_chain_meta(d)["disks"] == {"vda": "p/i"}
    assert catalog.last_point(d) == 2

    (row,) = catalog.list_chains(tmp_path, "u1")
    assert row["engine"] == "rbd" and row["disks"] == ["vda"]

    def no_tool(argv):
        raise AssertionError("an RBD chain is not dumped with virtnbdrestore")

    detail = catalog.chain_detail(tmp_path, "u1", "r", "c", runner=no_tool)
    assert detail["engine"] == "rbd"
    # Headers only: no walk of the data.
    assert [
        (r["file"], r["fromSnapshot"], "dataSize" in r) for r in detail["dump"]
    ] == [
        ("vda.full.data", None, False),
        ("vda.inc.ncbackup.1.data", "ncbackup-c-0", False),
    ]
    dump = catalog.rbd_dump(d)
    assert [(r["file"], r["dataSize"]) for r in dump] == [
        ("vda.full.data", 4),
        ("vda.inc.ncbackup.1.data", 2),
    ]
    assert catalog.parse_dump_stats(dump) == {
        "logical_bytes": 6,
        "virtual_bytes": 4096,
    }


def test_last_point(tmp_path):
    d = _seed(tmp_path, "u1", "r", "c", files=("vmconfig.xml",))
    assert catalog.last_point(d) is None  # no base
    (d / "vda.full.data").touch()
    assert catalog.last_point(d) == 0
    assert catalog.last_point(tmp_path / "missing") is None
