"""Backup command construction.

Pure, testable: turn a resolved backup request into the `virtnbdbackup` argv.
The runner prefix comes from the configurable `runner.backup_command` template
(placeholders substituted); the standard args are appended. Paths are keyed by
VM UUID. Running the argv lives in `manager.py`.
"""

from __future__ import annotations

import asyncio
import datetime
import enum
import json
import re
import shlex
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

from croniter import croniter

from ..ceph import rbd
from ..config import Vm
from ..hypervisor import vmstate

# lz4 level, zstd for Ceph RBD, used when a VM enables compression without
# picking one. Level 1 of either is the fastest that still compresses well:
# lz4 2 runs at half the speed for 5% smaller files.
DEFAULT_COMPRESS_LEVEL = 1


# Any flag whose name contains one of these is treated as carrying a secret.
# Commands are recorded on job rows and broadcast on the SSE stream, so err on
# the side of masking (a custom runner template may carry its own credentials).
_SECRET_FLAG_MARKERS = (
    "password",
    "passphrase",
    "secret",
    "token",
    "api-key",
    "apikey",
)


def _is_secret_flag(flag: str) -> bool:
    name = flag.lstrip("-").lower()
    return flag.startswith("-") and any(m in name for m in _SECRET_FLAG_MARKERS)


# The constant scripts run on a hypervisor, as they appear in an argv:
# verbatim (local), quoted (into the ssh command word, or into a script run
# locally), and quoted twice (into a script run over ssh).
_HOST_SCRIPTS = {
    form: tag
    for script, tag in (
        (rbd.HOST_SCRIPT, "<rbd-wrapper>"),
        (vmstate.HOST_SCRIPT, "<file-wrapper>"),
    )
    for form in (
        shlex.quote(script).replace("'", "'\"'\"'"),
        shlex.quote(script),
        script,
    )
}


def redact_argv(argv: list[str]) -> list[str]:
    """Copy of argv for display: secret flag values masked (e.g. --password X /
    --password=X) and the constant hypervisor scripts shortened to a tag."""
    out: list[str] = []
    mask_next = False
    for token in argv:
        for form, tag in _HOST_SCRIPTS.items():
            token = token.replace(form, tag)
        if mask_next:
            out.append("***")
            mask_next = False
            continue
        flag = token.split("=", 1)[0]
        if _is_secret_flag(flag):
            out.append(f"{flag}=***" if "=" in token else token)
            mask_next = "=" not in token
        else:
            out.append(token)
    return out


class BackupLevel(enum.StrEnum):
    AUTO = "auto"
    FULL = "full"
    INC = "inc"
    DIFF = "diff"
    COPY = "copy"


@dataclass
class BackupSpec:
    command_template: str  # runner.backup_command (may contain placeholders)
    uri: str  # resolved libvirt URI of the target hypervisor
    domain: str  # libvirt domain name on that hypervisor
    level: str  # auto | full | inc | diff | copy
    nbd_ip: str
    nbd_port: int
    nbd_tls: bool
    output_dir: Path  # {backup_dir}/{uuid}/{rotation}
    checkpoint_dir: Path  # chained: {backup_dir}/{uuid}/checkpoints; copy: per-backup
    compress: bool
    start_domain: bool
    scratch_dir: Path
    # For {placeholder} substitution in the command template:
    backup_dir: Path
    ssh_dir: Path
    hostname: str
    uuid: str
    # Disk selection (optional):
    raw: bool = False  # --raw (include raw disks)
    exclude_disks: list[str] | None = None  # --exclude (target dev names)
    threshold: int | None = None  # --threshold: min changed bytes to run an inc/diff
    # lz4 level for --compress; None → DEFAULT_COMPRESS_LEVEL
    compress_level: int | None = None
    compress_chunk_size: int | None = None  # --chunk-size; None → the tool's
    # SSH user/key for virtnbdbackup's own (paramiko) session → --ssh-user /
    # --ssh-private-key. That session is separate from the libvirt transport and
    # reads neither the URI's userinfo nor its keyfile=, so both are passed here.
    ssh_user: str | None = None
    ssh_private_key: str | None = None
    nbd_timeout: int = 120  # --nbd-timeout (runner.nbd_timeout)


@dataclass
class RestoreSpec:
    command_template: str  # runner.restore_command
    uri: str  # target hypervisor
    input_dir: Path  # the chain folder to restore from
    output_dir: Path  # where to reconstruct disks (per request)
    nbd_ip: str
    nbd_port: int
    nbd_tls: bool
    until: str | None = None  # -u: restore up to this checkpoint
    define: bool = False  # -c -D: register the domain (not started)
    name: str | None = None  # -N: define under this (non-conflicting) name
    disk: str | None = None  # -d: restore only this target dev (files-only)
    raw: bool = False  # -r: copy raw disks as-is
    backup_dir: Path = Path("/")
    ssh_dir: Path = Path("/")
    hostname: str = ""
    uuid: str = ""
    # SSH user/key for virtnbdrestore's own (paramiko) session → --ssh-user /
    # --ssh-private-key (see BackupSpec).
    ssh_user: str | None = None
    ssh_private_key: str | None = None
    nbd_timeout: int = 120  # --nbd-timeout (runner.nbd_timeout)


def build_restore_argv(spec: RestoreSpec) -> list[str]:
    """virtnbdrestore argv: substituted command template + standard restore args."""
    prefix = spec.command_template.format(
        backup_dir=spec.backup_dir,
        ssh_dir=spec.ssh_dir,
        hostname=spec.hostname,
        uuid=spec.uuid,
    )
    argv = shlex.split(prefix)
    argv += [
        "--uri",
        spec.uri,
        "--json",
        "-i",
        str(spec.input_dir),
        "-o",
        str(spec.output_dir),
    ]
    if spec.nbd_ip:  # omit for local (unix-socket) restores; see build_backup_argv
        argv += ["--nbd-ip", spec.nbd_ip]
    argv += ["--nbd-port", str(spec.nbd_port), "--nbd-timeout", str(spec.nbd_timeout)]
    if spec.until:
        argv += ["-u", spec.until]
    if spec.disk:
        argv += ["-d", spec.disk]  # single dev; virtnbdrestore -d takes one
    if spec.define:
        argv += ["-c", "-D"]  # adjust-config + define (not started)
    if spec.name:
        argv += ["-N", spec.name]
    if spec.raw:
        argv.append("-r")
    if spec.nbd_tls:
        argv.append("--tls")
    if spec.ssh_user:
        argv += ["--ssh-user", spec.ssh_user]
    if spec.ssh_private_key:
        argv += ["--ssh-private-key", spec.ssh_private_key]
    return argv


def with_nbd_port(argv: list[str], port: int) -> list[str]:
    """Copy of `argv` with the `--nbd-port` value replaced.

    Lets a job re-point its NBD data channel at a different port without
    rebuilding its spec — the port is the only thing that changes when the
    original turns out to be taken on the hypervisor. Returned unchanged if the
    flag is absent (a purely local phase like verify has no NBD channel).
    """
    out = list(argv)
    try:
        i = out.index("--nbd-port")
    except ValueError:
        return out
    if i + 1 < len(out):
        out[i + 1] = str(port)
    return out


def build_local_chain_argv(
    command_template: str,
    chain_dir: Path,
    op: str,
    *,
    backup_dir: Path = Path("/"),
    ssh_dir: Path = Path("/"),
    uuid: str = "",
) -> list[str]:
    """virtnbdrestore argv for a local chain operation (`-o verify` / `-o dump`).

    `verify` checks a chain in place; `dump` reads the sparsestream headers and
    prints a JSON array on stdout: per data file the disk name, `dataSize` and
    `virtualSize`. Both read local files only, so unlike a restore they need no
    hypervisor, NBD or SSH.
    """
    prefix = command_template.format(
        backup_dir=backup_dir, ssh_dir=ssh_dir, hostname="", uuid=uuid
    )
    return shlex.split(prefix) + ["--json", "-i", str(chain_dir), "-o", op]


def build_map_argv(
    command_template: str,
    source: Path,
    device: str,
    *,
    disk: str | None = None,
    until: str | None = None,
    listen_port: int | None = None,
    backup_dir: Path = Path("/"),
    uuid: str = "",
) -> list[str]:
    """virtnbdmap argv: map a chain to an NBD block device for read-only browsing.

    With `disk`, `source` is the chain folder and virtnbdmap finds that disk's
    files itself (`-a`): the base, the increments, and the newest differential
    taken since the last one. `until` ends them earlier: a checkpoint
    (`virtnbdbackup.2`) or the name of a data file. Without `disk`, `source` is
    one data file, mapped by itself: the base, for which nothing of a later
    backup is read. Reads come from the newest file holding each block; writes
    go to an nbdkit copy-on-write overlay, so the backup files are never
    modified.

    `listen_port` (`-p`) MUST be distinct per mount: nbdkit defaults to the standard
    NBD port 10809, so a second mount would fail with "Address already in use".

    Purely local, like verify. `--readonly` is deliberately not passed — the COW
    overlay already protects the backup, and a writable overlay lets journaled
    filesystems mount without `-o norecovery`.
    """
    prefix = command_template.format(
        backup_dir=backup_dir, ssh_dir=Path("/"), hostname="", uuid=uuid
    )
    argv = shlex.split(prefix) + ["--json", "-f", str(source)]
    if disk is not None:
        argv += ["-a", "--disk", disk]
        if until is not None:
            argv += ["--until", until]
    argv += [
        "-d",
        device,
        # nbdkit's request size limit: virtnbdmap's default 4096 splits every
        # read into 4 KiB plugin calls, about 5x slower.
        "-b",
        "4M",
    ]
    if listen_port is not None:
        argv += ["-p", str(listen_port)]
    return argv


def rotation_dir_name(vm: Vm, now: datetime.datetime) -> str:
    """Rotation-*period* folder name: for a chained VM the current period start from
    the rotation cron (a period groups one or more chains); for a `copy`, which is a
    standalone full needing its own folder, just this backup's timestamp."""
    if vm.rotation is None:
        return chain_dir_name(now)
    it: croniter = croniter(vm.rotation, now, ret_type=datetime.datetime)
    return it.get_prev().strftime("%Y%m%d_%H%M%S")


def chain_dir_name(now: datetime.datetime) -> str:
    """Chain-folder name: the timestamp the chain's full started (sorts chronologically)."""
    return now.strftime("%Y%m%d_%H%M%S")


def build_backup_argv(spec: BackupSpec) -> list[str]:
    """The full argv: substituted command template + standard virtnbdbackup args."""
    prefix = spec.command_template.format(
        backup_dir=spec.backup_dir,
        ssh_dir=spec.ssh_dir,
        hostname=spec.hostname,
        uuid=spec.uuid,
    )
    argv = shlex.split(prefix)
    argv += ["--uri", spec.uri, "--json", "--level", spec.level]
    # Only for a real NBD endpoint (remote/TCP). A local qemu:///system backup
    # has no nbd_ip and uses a unix socket — emitting an empty --nbd-ip is wrong.
    if spec.nbd_ip:
        argv += ["--nbd-ip", spec.nbd_ip]
    argv += [
        "--nbd-port",
        str(spec.nbd_port),
        # also without --nbd-ip: the URI alone may name a remote hypervisor
        "--nbd-timeout",
        str(spec.nbd_timeout),
        "--domain",
        spec.domain,
        "--output",
        str(spec.output_dir),
        "--checkpointdir",
        str(spec.checkpoint_dir),
        "--scratchdir",
        str(spec.scratch_dir),
    ]
    if spec.compress:
        argv.append(f"--compress={spec.compress_level or DEFAULT_COMPRESS_LEVEL}")
        if spec.compress_chunk_size:
            argv += ["--chunk-size", str(spec.compress_chunk_size)]
    if spec.nbd_tls:
        argv.append("--tls")
    if spec.start_domain:
        argv.append("--start-domain")
    if spec.raw:
        argv.append("--raw")
    if spec.exclude_disks:
        # virtnbdbackup --include takes only one disk, so "back up only these"
        # is expressed as excluding the complement (a list --exclude accepts).
        argv += ["--exclude", ",".join(spec.exclude_disks)]
    # --threshold gates a run that can be incremental: virtnbdbackup skips it when
    # the data changed since the last checkpoint is below it. Emit it for inc/diff
    # and auto, never for an explicit full/copy — they have no parent checkpoint, so
    # a full is never skipped.
    if spec.threshold is not None and spec.level in ("auto", "inc", "diff"):
        argv += ["--threshold", str(spec.threshold)]
    if spec.ssh_user:
        argv += ["--ssh-user", spec.ssh_user]
    if spec.ssh_private_key:
        argv += ["--ssh-private-key", spec.ssh_private_key]
    return argv


# ---- subprocess output parsing (virtnbdbackup/virtnbdrestore/virtnbdmap) ----
#
# All three run with `--json` (virtnbdbackup >= 2.53): every log message is one
# JSON object per line. Progress bars (tqdm) and anything printed outside the
# tools' logging (argparse errors, tracebacks, child processes) stay plain text.


@dataclass(frozen=True)
class LogRecord:
    """One `--json` log record."""

    level: str
    message: str
    time: str = ""
    module: str = ""
    function: str = ""
    thread: str = ""
    exception: str | None = None

    @property
    def text(self) -> str:
        """The record as log text, in the tools' plain-text layout."""
        line = (
            f"{self.time} {self.level} {self.module} - {self.function} "
            f"[{self.thread}]: {self.message}"
        )
        return f"{line}\n{self.exception}" if self.exception else line


_JSON = json.JSONDecoder()


def parse_log_record(line: str) -> LogRecord | None:
    """The `--json` record in `line`, or None when it is not one (plain text)."""
    line = line.strip()
    if not line.startswith("{"):
        return None
    try:
        return _log_record(json.loads(line))
    except ValueError:
        return None


def _log_record(data: object) -> LogRecord | None:
    if not isinstance(data, dict):
        return None
    level, message = data.get("level"), data.get("message")
    if not isinstance(level, str) or not isinstance(message, str):
        return None
    exception = data.get("exception")
    return LogRecord(
        level=level,
        message=message,
        time=str(data.get("time", "")),
        module=str(data.get("module", "")),
        function=str(data.get("function", "")),
        thread=str(data.get("thread", "")),
        exception=exception if isinstance(exception, str) else None,
    )


def split_log_records(text: str) -> tuple[str, list[LogRecord]]:
    """`text` without the `--json` records within it, and those records: one
    logged while a progress bar was drawn shares the bar's line."""
    records: list[LogRecord] = []
    rest: list[str] = []
    start = 0
    at = text.find("{")
    while at >= 0:
        try:
            data, end = _JSON.raw_decode(text, at)
        except ValueError:
            end = at + 1
        else:
            if (record := _log_record(data)) is not None:
                records.append(record)
                rest.append(text[start:at])
                start = end
        at = text.find("{", end)
    rest.append(text[start:])
    return "".join(rest), records


def parse_log_records(output: str) -> list[LogRecord]:
    """Every `--json` record in captured output; other lines are dropped."""
    return [r for line in output.splitlines() if (r := parse_log_record(line))]


# Read size for draining a subprocess pipe (see iter_output).
_READ_CHUNK = 65536

# ANSI CSI escape sequences (cursor moves, line clears). tqdm emits cursor-up
# (ESC[A) between concurrent progress bars; stripped from captured output so
# they don't render as literal "[A".
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

# A tqdm progress-bar frame, by its "<pct>%|" signature (e.g. "  3%|▎   |").
# Matches whether the frame is \r- or \n-terminated, so positioned multi-disk
# bars (which end each frame with \n) are still treated as in-place progress.
PROGRESS_RE = re.compile(r"\d{1,3}%\|")

# Output line/redraw separators. "\r\n" first so it matches as one unit.
_SEP_RE = re.compile(r"\r\n|\n|\r")


async def iter_output(stream: asyncio.StreamReader) -> AsyncIterator[tuple[str, str]]:
    """Yield (text, terminator) output segments, splitting on both \\n and \\r.

    The default `async for line in stream` splits on \\n only, so a progress
    bar that redraws with carriage returns (tqdm, as virtnbdbackup uses) would
    pile up as one giant line — or a flood of separate ones. Splitting on \\r
    too makes each redraw a discrete segment tagged with its terminator:
    "\\n" = a committed line, "\\r" = an in-place progress redraw. "\\r\\n" is
    treated as a single "\\n". A lone trailing "\\r" is held back in case the
    "\\n" of a "\\r\\n" lands in the next read.
    """
    buf = ""
    while True:
        chunk = await stream.read(_READ_CHUNK)
        if not chunk:
            break
        buf += chunk.decode(errors="replace")
        # A trailing "\r" might be the first half of "\r\n" — keep it buffered.
        limit = len(buf) - 1 if buf.endswith("\r") else len(buf)
        start = 0
        for m in _SEP_RE.finditer(buf, 0, limit):
            # "\r\n" and "\n" → committed line; lone "\r" → in-place redraw.
            yield buf[start : m.start()], ("\r" if m.group() == "\r" else "\n")
            start = m.end()
        buf = buf[start:]
    if buf:  # trailing partial with no terminator at EOF
        yield buf, "\n"
