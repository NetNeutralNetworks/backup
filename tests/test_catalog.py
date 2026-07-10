import subprocess

from nc_backup import catalog


def _seed(tmp_path, uuid, rotation, chain, files=("vda.full.data", "vmconfig.full.xml")):
    d = tmp_path / uuid / rotation / chain
    d.mkdir(parents=True)
    for f in files:
        (d / f).write_bytes(b"x" * 10)
    return d


def test_list_chains_newest_first_skips_reserved(tmp_path):
    _seed(tmp_path, "u1", "20240701_000000", "20240701_000000")
    _seed(tmp_path, "u1", "20240701_000000", "20240715_120000",
          files=("vda.full.data", "vda.inc.c1.data"))
    (tmp_path / "u1" / "checkpoints").mkdir()  # reserved — ignored
    (tmp_path / "u1" / "logs").mkdir()

    chains = catalog.list_chains(tmp_path, "u1")
    assert [c["chain"] for c in chains] == ["20240715_120000", "20240701_000000"]
    assert chains[0]["points"] == 2  # two .data files
    assert chains[0]["size_bytes"] > 0


def test_list_chains_absent_vm(tmp_path):
    assert catalog.list_chains(tmp_path, "nope") == []


def test_chain_detail_with_dump(tmp_path):
    _seed(tmp_path, "u1", "r", "c")

    def runner(argv):
        assert argv[-2:] == ["-o", "dump"]
        return subprocess.CompletedProcess(argv, 0, stdout="DUMP", stderr="")

    detail = catalog.chain_detail(tmp_path, "u1", "r", "c", runner=runner)
    assert detail["dump"] == "DUMP"
    assert any(f["name"] == "vda.full.data" for f in detail["files"])


def test_chain_detail_missing(tmp_path):
    assert catalog.chain_detail(tmp_path, "u1", "r", "c") is None


def test_delete_chain_removes_and_prunes_empty_period(tmp_path):
    _seed(tmp_path, "u1", "r", "c")
    assert catalog.delete_chain(tmp_path, "u1", "r", "c") is True
    assert not (tmp_path / "u1" / "r" / "c").exists()
    assert not (tmp_path / "u1" / "r").exists()  # empty period pruned
    assert catalog.delete_chain(tmp_path, "u1", "r", "c") is False  # already gone


def test_count_chains(tmp_path):
    _seed(tmp_path, "u1", "r", "c1")
    _seed(tmp_path, "u1", "r", "c2")
    assert catalog.count_chains(tmp_path, "u1") == 2
