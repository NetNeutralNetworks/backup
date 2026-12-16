"""rbd: name validation, argv construction, output parsing, the host script."""

import os
import subprocess

import pytest

from nc_backup.ceph import rbd
from nc_backup.hypervisor import remote

SECRET = "5f2a1c3e-0d4b-4a6f-9b7e-1c2d3e4f5a6b"
AUTH = rbd.CephAuth(("10.0.0.1:6789", "[fd00::2]:3300"), "libvirt", SECRET.upper())
IMAGE = rbd.Image("vms", "disk-1", auth=AUTH)
SNAP = rbd.snap_name("20261215_101500", 1)


def test_image_spec_and_parse():
    assert IMAGE.spec == "vms/disk-1"
    assert rbd.Image.parse("vms/tenant/disk-1").spec == "vms/tenant/disk-1"
    assert AUTH.secret == SECRET  # canonicalized


@pytest.mark.parametrize(
    "spec", ["vms", "a/b/c/d", "vms/-rf", "vms/a b", "vms/a@b", ""]
)
def test_image_parse_rejects_unsafe(spec):
    with pytest.raises(rbd.InvalidName):
        rbd.Image.parse(spec)


@pytest.mark.parametrize(
    "mons, user, secret",
    [
        (("-oProxyCommand=x",), "libvirt", SECRET),
        (("host;reboot",), "libvirt", SECRET),
        ((), "-x", SECRET),
        ((), "libvirt", "not-a-uuid"),
    ],
)
def test_auth_rejects_unsafe(mons, user, secret):
    with pytest.raises(rbd.InvalidName):
        rbd.CephAuth(mons, user, secret)


def test_snapshot_commands():
    assert SNAP == "ncbackup-20261215_101500-1"
    assert rbd.snap_create(IMAGE, SNAP)[-1] == f"vms/disk-1@{SNAP}"
    assert rbd.snap_rm(IMAGE, SNAP)[:2] == ["snap", "rm"]
    assert rbd.snap_ls(IMAGE) == ["snap", "ls", "--format", "json", "vms/disk-1"]


def test_only_own_snapshots_are_addressed():
    """A snapshot outside the ncbackup- prefix is never created or removed."""
    for build in (rbd.snap_create, rbd.snap_rm, rbd.export_diff):
        with pytest.raises(rbd.InvalidName):
            build(IMAGE, "cloudstack-snap")
    with pytest.raises(rbd.InvalidName):
        rbd.export_diff(IMAGE, SNAP, from_snap="other")
    with pytest.raises(rbd.InvalidName):
        rbd.diff(IMAGE, "other")


def test_export_diff_full_and_incremental():
    assert rbd.export_diff(IMAGE, SNAP) == ["export-diff", f"vms/disk-1@{SNAP}", "-"]
    parent = rbd.snap_name("20261215_101500", 0)
    assert rbd.export_diff(IMAGE, SNAP, parent) == [
        "export-diff",
        "--from-snap",
        parent,
        f"vms/disk-1@{SNAP}",
        "-",
    ]


def test_host_argv_carries_credentials_as_positionals():
    argv = rbd.host_argv(IMAGE, rbd.snap_ls(IMAGE))
    assert argv[:4] == ["sh", "-c", rbd.HOST_SCRIPT, "sh"]
    assert argv[4:7] == ["10.0.0.1:6789,[fd00::2]:3300", "libvirt", SECRET]
    assert argv[7:] == rbd.snap_ls(IMAGE)
    assert rbd.host_argv(rbd.Image("vms", "d"), ["du"])[4:] == ["", "", "", "du"]


def test_parsers():
    assert rbd.parse_snap_names('[{"id":4,"name":"ncbackup-x-0","size":1}]') == [
        "ncbackup-x-0"
    ]
    diff = '[{"offset":0,"length":4096,"exists":"true"},{"offset":8192,"length":512,"exists":"false"}]'
    assert rbd.parse_diff_bytes(diff) == 4096
    assert rbd.parse_diff_bytes("[]") == 0
    du = (
        '{"images":[{"name":"d","snapshot":"ncbackup-x-0","used_size":100},'
        '{"name":"d","provisioned_size":500,"used_size":23}]}'
    )
    assert rbd.parse_du_bytes(du) == 123


@pytest.mark.parametrize(
    "parse", [rbd.parse_snap_names, rbd.parse_diff_bytes, rbd.parse_du_bytes]
)
@pytest.mark.parametrize("stdout", ["", "rbd: error", '"text"', "[1]", "{"])
def test_parsers_reject_unexpected_output(parse, stdout):
    with pytest.raises((ValueError, KeyError, TypeError)):
        parse(stdout)


# ---- the host script, run for real against fake rbd/virsh ---------------------


def _fake_host(tmp_path):
    """A PATH with fake `rbd` and `virsh`, and the script pointed at a writable
    key dir (production uses /run)."""
    bindir, keydir = tmp_path / "bin", tmp_path / "run"
    bindir.mkdir()
    keydir.mkdir()
    (bindir / "rbd").write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$@" >"$OUT/args"\n'
        'while [ $# -gt 0 ]; do [ "$1" = --keyfile ] && cat "$2" >"$OUT/key" && '
        'stat -c %a "$2" >"$OUT/mode"; shift; done\n'
        'exit "${RBD_RC:-0}"\n'
    )
    (bindir / "virsh").write_text(
        '#!/bin/sh\n[ "$3" = secret-get-value ] || exit 9\necho "KEY-for-$4"\n'
    )
    for tool in ("rbd", "virsh"):
        (bindir / tool).chmod(0o755)
    script = rbd.HOST_SCRIPT.replace("/run/", f"{keydir}/")
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "OUT": str(tmp_path)}
    return script, env, keydir


def _run_script(script, env, image, args, **extra_env):
    argv = rbd.host_argv(image, args)
    argv[2] = script
    # Through a shell, exactly as ssh would hand it to the remote one.
    wrapped = remote.command(["sh", "-c", 'eval "$1"', "sh"], argv)
    return subprocess.run(
        wrapped, env={**env, **extra_env}, capture_output=True, text=True
    )


def test_host_script_reads_key_on_host_and_cleans_up(tmp_path):
    script, env, keydir = _fake_host(tmp_path)
    result = _run_script(script, env, IMAGE, rbd.snap_ls(IMAGE))
    assert result.returncode == 0, result.stderr
    args = (tmp_path / "args").read_text().splitlines()
    # Passed when this machine has no /etc/ceph/ceph.conf.
    assert ("--no-config-file" in args) is not os.path.exists("/etc/ceph/ceph.conf")
    args = [a for a in args if a != "--no-config-file"]
    assert args[:2] == ["--id", "libvirt"] and args[2] == "--keyfile"
    assert args[4:6] == ["-m", "10.0.0.1:6789,[fd00::2]:3300"]
    assert args[6:] == rbd.snap_ls(IMAGE)
    assert (tmp_path / "key").read_text().strip() == f"KEY-for-{SECRET}"
    assert (tmp_path / "mode").read_text().strip() == "600"
    assert os.listdir(keydir) == []  # key file removed


def test_host_script_propagates_failure_and_still_cleans_up(tmp_path):
    script, env, keydir = _fake_host(tmp_path)
    result = _run_script(script, env, IMAGE, ["du"], RBD_RC="3")
    assert result.returncode == 3
    assert os.listdir(keydir) == []


def test_host_script_without_auth_uses_host_config(tmp_path):
    script, env, keydir = _fake_host(tmp_path)
    result = _run_script(script, env, rbd.Image("vms", "disk-1"), ["du", "vms/disk-1"])
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "args").read_text().splitlines() == ["du", "vms/disk-1"]
    assert not (tmp_path / "key").exists() and os.listdir(keydir) == []


def test_host_script_reports_missing_rbd(tmp_path):
    script, env, _ = _fake_host(tmp_path)
    bindir = tmp_path / "bin"
    (bindir / "rbd").unlink()
    (bindir / "sh").symlink_to("/bin/sh")
    # PATH holds only the fake dir, so a real rbd on the test machine isn't found.
    result = _run_script(script, env, IMAGE, ["du"], PATH=str(bindir))
    assert result.returncode == 127 and "ceph-common" in result.stderr


def test_chain_file_names():
    assert rbd.data_file("vda", "full", 0) == "vda.full.data"
    assert rbd.data_file("vda", "copy", 0) == "vda.copy.data"
    assert rbd.data_file("vdb", "inc", 3) == "vdb.inc.ncbackup.3.data"
    assert rbd.config_file(3) == "vmconfig.ncbackup.3.xml"
    with pytest.raises(rbd.InvalidName):
        rbd.data_file("../vda", "full", 0)


def test_create_builds_the_image_like_the_one_saved():
    image = rbd.Image("libvirt", "guest-vda-restored-1")
    assert rbd.create(image) == [
        "create",
        "--size",
        "1",
        "libvirt/guest-vda-restored-1",
    ]
    info = {
        "size": 1 << 30,
        "object_size": 1 << 20,
        # striping and data-pool follow from their options; the rest is state
        "features": ["fast-diff", "layering", "striping", "data-pool", "operations"],
        "stripe_unit": 65536,
        "stripe_count": 4,
        "data_pool": "ec",
    }
    build = ["--object-size", "1048576", "--image-feature", "layering,fast-diff"]
    build += ["--stripe-unit", "65536", "--stripe-count", "4"]
    assert rbd.create_options(info, data_pool=True) == [*build, "--data-pool", "ec"]
    assert rbd.create_options(info, data_pool=False) == build
    assert rbd.create_options({}, data_pool=True) == []
    assert rbd.create(image, build)[3:] == [*build, image.spec]


@pytest.mark.parametrize(
    "info",
    [
        [],
        {"object_size": "4194304 --image-shared"},
        {"object_size": True},
        {"object_size": -1},
        {"features": "layering"},
        {"features": ["striping"], "stripe_unit": 65536},  # no count
        {"data_pool": "-p"},
        {"data_pool": "a/b"},
    ],
)
def test_create_options_refuse_unsafe_values(info):
    with pytest.raises(ValueError):
        rbd.create_options(info, data_pool=True)


def test_wrapper_script_is_shortened_for_display():
    from nc_backup.hypervisor import remote
    from nc_backup.jobs.engine import redact_argv

    image = rbd.Image("pool", "image")
    local = rbd.host_argv(image, rbd.snap_ls(image))
    over_ssh = remote.command(["ssh", "--", "root@hv"], local)
    for argv in (local, over_ssh):
        shown = " ".join(redact_argv(argv))
        assert "<rbd-wrapper>" in shown and "snap ls" in shown
        assert "mktemp" not in shown


def _together(tmp_path, name: str) -> list[str]:
    """A command that leaves its mark, then waits up to 5 s for the other's."""
    other = "b" if name == "a" else "a"
    return [
        "sh",
        "-c",
        f'touch "$1/{name}"; i=0; while [ ! -e "$1/{other}" ] && [ $i -lt 500 ]; '
        f'do sleep 0.01; i=$((i+1)); done; [ -e "$1/{other}" ] && echo "{name} saw {other}"',
        "sh",
        str(tmp_path),
    ]


@pytest.mark.parametrize("over_ssh", [False, True])
def test_parallel_argv_runs_the_commands_side_by_side(tmp_path, over_ssh):
    commands = [
        _together(tmp_path, "a"),
        _together(tmp_path, "b"),
        ["sh", "-c", 'printf "%s\\n" "$1" >&2; exit 3', "sh", "it's $HOME `x`"],
    ]
    argv = rbd.parallel_argv(commands)
    if over_ssh:  # the one word ssh hands the remote shell
        argv = ["sh", "-c", remote.command(["ssh", "host"], argv)[-1]]
    result = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    assert rbd.parse_parallel(result.stdout, 3) == [0, 0, 3]
    assert result.stderr.splitlines() == [
        "0: a saw b",
        "1: b saw a",
        "2: it's $HOME `x`",
    ]


def test_parse_parallel_leaves_unreported_commands_unknown():
    assert rbd.parse_parallel("0 0\nnoise\n7 1\n1 x\n", 3) == [0, None, None]


def test_the_wrapper_stays_redacted_inside_a_parallel_command():
    from nc_backup.jobs import engine

    commands = [rbd.host_argv(IMAGE, rbd.snap_create(IMAGE, "ncbackup-c-0"))] * 2
    for prefix in ([], ["ssh", "host"]):
        shown = " ".join(
            engine.redact_argv(remote.command(prefix, rbd.parallel_argv(commands)))
        )
        assert shown.count("<rbd-wrapper>") == 2
        assert "secret-get-value" not in shown
