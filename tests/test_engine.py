import datetime
from pathlib import Path

from nc_backup.config import Vm
from nc_backup.jobs.engine import (
    BackupSpec,
    RestoreSpec,
    build_backup_argv,
    build_map_argv,
    build_restore_argv,
    chain_dir_name,
    redact_argv,
    rotation_dir_name,
    with_nbd_port,
)


def test_build_map_argv_lets_virtnbdmap_find_the_chain():
    argv = build_map_argv("virtnbdmap", Path("/b/u/r/c"), "/dev/nbd8", disk="vda")
    assert argv == [
        "virtnbdmap",
        "--json",
        "-f",
        "/b/u/r/c",
        "-a",
        "--disk",
        "vda",
        "-d",
        "/dev/nbd8",
        "-b",
        "4M",
    ]
    argv = build_map_argv(
        "virtnbdmap",
        Path("/b/u/r/c"),
        "/dev/nbd8",
        disk="vda",
        until="virtnbdbackup.2",
        listen_port=10908,
    )
    assert argv[7:9] == ["--until", "virtnbdbackup.2"]
    assert argv[-2:] == ["-p", "10908"]


def test_build_map_argv_maps_one_file_by_itself():
    argv = build_map_argv("virtnbdmap", Path("/b/u/r/c/vda.full.data"), "/dev/nbd8")
    assert argv[:4] == ["virtnbdmap", "--json", "-f", "/b/u/r/c/vda.full.data"]
    assert not {"-a", "--disk", "--until"} & set(argv)


def _spec(**over):
    base = dict(
        command_template="virtnbdbackup",
        uri="qemu+ssh://root@hv/system",
        domain="FW02",
        level="full",
        nbd_ip="10.0.0.1",
        nbd_port=20001,
        nbd_tls=False,
        output_dir=Path("/b/a1a1a1a1-1111-1111-1111-111111111111/2024"),
        checkpoint_dir=Path("/b/a1a1a1a1-1111-1111-1111-111111111111/checkpoints"),
        compress=False,
        start_domain=False,
        scratch_dir=Path("/var/tmp"),
        backup_dir=Path("/b"),
        ssh_dir=Path("/ssh"),
        hostname="host",
        uuid="a1a1a1a1-1111-1111-1111-111111111111",
    )
    base.update(over)
    return BackupSpec(**base)


def test_argv_standard_args():
    argv = build_backup_argv(_spec())
    assert argv[0] == "virtnbdbackup"
    assert argv[argv.index("--uri") + 1] == "qemu+ssh://root@hv/system"
    assert argv[argv.index("--level") + 1] == "full"
    assert argv[argv.index("--domain") + 1] == "FW02"
    assert (
        argv[argv.index("--output") + 1]
        == "/b/a1a1a1a1-1111-1111-1111-111111111111/2024"
    )
    assert (
        argv[argv.index("--checkpointdir") + 1]
        == "/b/a1a1a1a1-1111-1111-1111-111111111111/checkpoints"
    )
    assert argv[argv.index("--nbd-ip") + 1] == "10.0.0.1"
    assert argv[argv.index("--nbd-timeout") + 1] == "120"
    assert argv[argv.index("--nbd-port") + 1] == "20001"
    assert not {
        "--compress=1",
        "--tls",
        "--start-domain",
        "--raw",
        "--exclude",
        "--ssh-private-key",
        "--ssh-user",
    } & set(argv)


def test_argv_omits_empty_nbd_ip():
    # Local qemu:///system backups have no nbd_ip (unix socket) — the flag must
    # be omitted entirely, not emitted with an empty value ("--nbd-ip  --nbd-port").
    for ip in ("", None):
        argv = build_backup_argv(_spec(nbd_ip=ip))
        assert "--nbd-ip" not in argv
        # still passed: the URI alone may name a remote hypervisor
        assert argv[argv.index("--nbd-timeout") + 1] == "120"
        assert argv[argv.index("--nbd-port") + 1] == "20001"  # port still passed
    argv = build_restore_argv(_rspec(nbd_ip=""))
    assert "--nbd-ip" not in argv
    assert argv[argv.index("--nbd-timeout") + 1] == "120"


def test_argv_nbd_timeout_follows_the_spec():
    argv = build_backup_argv(_spec(nbd_timeout=0))
    assert argv[argv.index("--nbd-timeout") + 1] == "0"
    argv = build_restore_argv(_rspec(nbd_timeout=30))
    assert argv[argv.index("--nbd-timeout") + 1] == "30"


def test_argv_optional_flags():
    argv = build_backup_argv(_spec(compress=True, nbd_tls=True, start_domain=True))
    assert "--compress=1" in argv and "--tls" in argv and "--start-domain" in argv


def test_argv_compress_chunk_size():
    argv = build_backup_argv(_spec(compress=True, compress_chunk_size=4194304))
    assert argv[argv.index("--chunk-size") + 1] == "4194304"
    # The tool's own without one, and nothing with compress off.
    assert "--chunk-size" not in build_backup_argv(_spec(compress=True))
    assert "--chunk-size" not in build_backup_argv(_spec(compress_chunk_size=65536))


def test_argv_compress_level():
    # An explicit per-VM level overrides the default...
    argv = build_backup_argv(_spec(compress=True, compress_level=3))
    assert "--compress=3" in argv and "--compress=1" not in argv
    # ...and a level with compress off emits nothing.
    assert not any(
        a.startswith("--compress") for a in build_backup_argv(_spec(compress_level=3))
    )


def test_with_nbd_port_replaces_only_the_port():
    argv = build_backup_argv(_spec(compress=True))
    out = with_nbd_port(argv, 20042)
    assert out[out.index("--nbd-port") + 1] == "20042"
    # Everything else — including the input — is untouched.
    assert argv[argv.index("--nbd-port") + 1] == "20001"
    assert out[: out.index("--nbd-port")] == argv[: argv.index("--nbd-port")]
    assert out[out.index("--nbd-port") + 2 :] == argv[argv.index("--nbd-port") + 2 :]
    # A restore argv works the same way; a purely local argv has no port to move.
    assert with_nbd_port(build_restore_argv(_rspec()), 20042).count("20042") == 1
    assert with_nbd_port(["virtnbdrestore", "-o", "verify"], 20042) == [
        "virtnbdrestore",
        "-o",
        "verify",
    ]


def test_argv_raw_and_disk_selection():
    argv = build_backup_argv(_spec(raw=True, exclude_disks=["vdb", "vdc"]))
    assert "--raw" in argv
    assert argv[argv.index("--exclude") + 1] == "vdb,vdc"


def test_argv_threshold_for_inc_diff_and_auto():
    # threshold gates runs that can be incremental (auto resolves to inc)...
    for level in ("inc", "diff", "auto"):
        argv = build_backup_argv(_spec(level=level, threshold=3311264))
        assert argv[argv.index("--threshold") + 1] == "3311264"
    # 0 is a valid explicit threshold, unlike unset
    assert "--threshold" in build_backup_argv(_spec(level="inc", threshold=0))
    assert "--threshold" not in build_backup_argv(_spec(level="inc"))


def test_argv_threshold_never_skips_full_or_copy():
    # ...but a full/copy has no parent checkpoint, so --threshold must not be
    # passed — a full is never skipped for being smaller than the threshold.
    for level in ("full", "copy"):
        assert "--threshold" not in build_backup_argv(_spec(level=level, threshold=10))


def test_verify_argv():
    from nc_backup.jobs.engine import build_local_chain_argv

    argv = build_local_chain_argv(
        "virtnbdrestore",
        Path("/b/a1a1a1a1-1111-1111-1111-111111111111/rot/chain"),
        "verify",
        uuid="a1a1a1a1-1111-1111-1111-111111111111",
    )
    assert argv == [
        "virtnbdrestore",
        "--json",
        "-i",
        "/b/a1a1a1a1-1111-1111-1111-111111111111/rot/chain",
        "-o",
        "verify",
    ]


def test_verify_argv_template_placeholders():
    from nc_backup.jobs.engine import build_local_chain_argv

    tmpl = "docker run -v {backup_dir}:{backup_dir} img virtnbdrestore"
    argv = build_local_chain_argv(
        tmpl,
        Path("/b/a1a1a1a1-1111-1111-1111-111111111111/rot/chain"),
        "verify",
        backup_dir=Path("/b"),
        uuid="a1a1a1a1-1111-1111-1111-111111111111",
    )
    assert "/b:/b" in argv
    assert argv[-4:] == [
        "-i",
        "/b/a1a1a1a1-1111-1111-1111-111111111111/rot/chain",
        "-o",
        "verify",
    ]


def test_argv_ssh_private_key():
    # virtnbdbackup's own SSH session ignores the URI keyfile=, so the key is
    # passed explicitly as --ssh-private-key (v2.47+).
    argv = build_backup_argv(_spec(ssh_private_key="/ssh/id_ed25519"))
    assert argv[argv.index("--ssh-private-key") + 1] == "/ssh/id_ed25519"


def test_argv_ssh_user():
    # virtnbdbackup's own SSH session doesn't read the URI userinfo (a +tls
    # URI's username is a libvirt identity), so the ssh login user is passed.
    argv = build_backup_argv(_spec(ssh_user="root"))
    assert argv[argv.index("--ssh-user") + 1] == "root"


def test_argv_docker_template_placeholders():
    tmpl = (
        "docker run --rm -v {backup_dir}:{backup_dir} "
        "--name nc-backup-{uuid} img virtnbdbackup"
    )
    argv = build_backup_argv(
        _spec(command_template=tmpl, backup_dir=Path("/data"), uuid="abc")
    )
    assert argv[:3] == ["docker", "run", "--rm"]
    assert "/data:/data" in argv
    assert "nc-backup-abc" in argv
    assert argv[argv.index("img") + 1] == "virtnbdbackup"


def _rspec(**over):
    base = dict(
        command_template="virtnbdrestore",
        uri="qemu:///system",
        input_dir=Path("/b/u/r/c"),
        output_dir=Path("/out"),
        nbd_ip="127.0.0.1",
        nbd_port=10809,
        nbd_tls=False,
    )
    base.update(over)
    return RestoreSpec(**base)


def test_restore_argv_files_only():
    argv = build_restore_argv(_rspec())
    assert argv[0] == "virtnbdrestore"
    assert argv[argv.index("-i") + 1] == "/b/u/r/c"
    assert argv[argv.index("-o") + 1] == "/out"
    assert argv[argv.index("--uri") + 1] == "qemu:///system"
    assert not {
        "-c",
        "-D",
        "-N",
        "-r",
        "-u",
        "-d",
        "--tls",
        "--ssh-user",
        "--ssh-private-key",
    } & set(argv)


def test_restore_argv_single_disk():
    argv = build_restore_argv(_rspec(disk="vdb"))
    assert argv[argv.index("-d") + 1] == "vdb"


def test_restore_argv_ssh_flags():
    argv = build_restore_argv(
        _rspec(ssh_private_key="/ssh/id_ed25519", ssh_user="root")
    )
    assert argv[argv.index("--ssh-private-key") + 1] == "/ssh/id_ed25519"
    assert argv[argv.index("--ssh-user") + 1] == "root"


def test_restore_argv_define_with_name_until_raw_tls():
    argv = build_restore_argv(
        _rspec(
            define=True,
            name="vm-restored",
            until="virtnbdbackup.2",
            raw=True,
            nbd_tls=True,
        )
    )
    assert "-c" in argv and "-D" in argv
    assert argv[argv.index("-N") + 1] == "vm-restored"
    assert argv[argv.index("-u") + 1] == "virtnbdbackup.2"
    assert "-r" in argv and "--tls" in argv


def test_rotation_dir_name_auto_is_cron_period():
    now = datetime.datetime(2024, 7, 15, 12, 0, tzinfo=datetime.UTC)
    # Monthly rotation → the period start for a chained (auto) VM.
    assert (
        rotation_dir_name(
            Vm(
                uuid="00000000-0000-0000-0000-000000000000",
                type="auto",
                rotation="0 0 1 * *",
            ),
            now,
        )
        == "20240701_000000"
    )


def test_rotation_dir_name_copy_is_per_backup():
    now = datetime.datetime(2024, 7, 15, 12, 0, tzinfo=datetime.UTC)
    vm = Vm(uuid="00000000-0000-0000-0000-000000000000", type="copy")
    # Each copy gets its own folder → the period is this backup's timestamp.
    assert rotation_dir_name(vm, now) == "20240715_120000"


def test_chain_dir_name_is_parseable_timestamp():
    now = datetime.datetime(2024, 7, 5, 9, 8, 7, tzinfo=datetime.UTC)
    assert chain_dir_name(now) == "20240705_090807"


def test_redact_argv_masks_secretish_flags():
    # Commands are stored/streamed; any secret-looking flag is masked (a custom
    # runner template may carry its own creds).
    assert redact_argv(["x", "--password", "s", "-d", "vm"]) == [
        "x",
        "--password",
        "***",
        "-d",
        "vm",
    ]
    assert redact_argv(["x", "--password=s"]) == ["x", "--password=***"]
    assert redact_argv(["x", "--api-key", "k"]) == ["x", "--api-key", "***"]
    assert redact_argv(["x", "--auth-token=t"]) == ["x", "--auth-token=***"]
    assert redact_argv(["x", "--client-secret", "s"]) == ["x", "--client-secret", "***"]
    # Other flags and non-flag tokens containing marker words are left alone.
    assert redact_argv(["x", "--uri", "qemu:///system"]) == [
        "x",
        "--uri",
        "qemu:///system",
    ]
    assert redact_argv(["backup-password-tool", "-d", "vm"]) == [
        "backup-password-tool",
        "-d",
        "vm",
    ]


# ---- --json log records ------------------------------------------------------


def test_parse_log_record_reads_a_json_record():
    from nc_backup.jobs.engine import parse_log_record

    rec = parse_log_record(
        '  {"time": "[2026-01-01 00:00:00]", "level": "ERROR", "name": "root", '
        '"module": "disk", "function": "backup", "thread": "vda", '
        '"message": "boom", "exception": "Traceback\\nValueError: x"}\n'
    )
    assert rec is not None
    assert (rec.level, rec.message, rec.module, rec.thread) == (
        "ERROR",
        "boom",
        "disk",
        "vda",
    )
    assert rec.exception == "Traceback\nValueError: x"
    assert rec.text == (
        "[2026-01-01 00:00:00] ERROR disk - backup [vda]: boom\n"
        "Traceback\nValueError: x"
    )


def test_records_logged_into_a_progress_frame_are_found():
    from conftest import json_record

    from nc_backup.jobs.engine import parse_log_record, split_log_records

    bar = "restoring disk [vda]:   0%|          | 0.00/1.00G [00:00<?, ?B/s]"
    error, info = json_record("failed write", "ERROR"), json_record("next")
    assert parse_log_record(bar + error) is None
    frame, found = split_log_records(f"{bar}{error}{bar}{info} {{")
    assert frame == f"{bar}{bar} {{"
    assert [(r.level, r.message) for r in found] == [
        ("ERROR", "failed write"),
        ("INFO", "next"),
    ]
    for none in (bar, "{", '{"level": 1}', '[{"a": {}}]', ""):
        assert split_log_records(none) == (none, [])


def test_parse_log_record_rejects_everything_else():
    from nc_backup.jobs.engine import parse_log_record

    for line in (
        "",
        "plain text",
        "saving disk vda:  50%|OO  | 1/2",
        "{not json",
        "[1, 2]",
        '{"level": "INFO"}',  # no message
        '{"message": "x"}',  # no level
        '{"level": 1, "message": "x"}',
        '{"level": "INFO", "message": ["x"]}',
    ):
        assert parse_log_record(line) is None, line


def test_parse_log_records_keeps_only_records():
    from nc_backup.jobs.engine import parse_log_records

    out = 'noise\n{"level": "INFO", "message": "a"}\n\n{"level": "INFO", "message": "b"}\n'
    assert [r.message for r in parse_log_records(out)] == ["a", "b"]
