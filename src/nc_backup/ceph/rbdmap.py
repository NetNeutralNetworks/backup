"""Map one disk of an RBD chain to an NBD block device.

The counterpart of `virtnbdmap` for chains written by the RBD engine: nbdkit
serves the chain's diff files through `rbdmap_plugin.py` (nothing is copied),
its copy-on-write filter takes the writes a mount makes, and `qemu-nbd` binds
the export to `/dev/nbdN`. Runs until signalled, like `virtnbdmap`, and logs
the same "Done mapping" record once the device is usable.

    python -m nc_backup.ceph.rbdmap -f <chain dir> -a --disk vda -d /dev/nbd0 -p 10900

As with `virtnbdmap`, `-a` finds the disk's files in a chain folder and
`--until` ends them at a restore point (`ncbackup.1`) or a data file; without
`-a`, `-f` lists the files.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import signal
import socket
import subprocess
import sys
import time

_HERE = pathlib.Path(__file__).parent
DONE = "Done mapping backup image"


def argv(
    source: pathlib.Path,
    device: str,
    port: int,
    *,
    disk: str | None = None,
    until: str | None = None,
) -> list[str]:
    """The command that maps `disk` of the chain in folder `source` to
    `device`, up to `until`; without `disk`, the one file `source`."""
    out = [sys.executable, "-m", __name__, "-f", str(source)]
    if disk is not None:
        out += ["-a", "--disk", disk]
        if until is not None:
            out += ["--until", until]
    return out + ["-d", device, "-p", str(port)]


def _sequence(
    chain_dir: pathlib.Path, disk: str, until: str | None
) -> list[pathlib.Path]:
    """The files of `disk` up to `until`; ValueError when there are none or
    `until` names nothing in the chain."""
    from ..repository import catalog  # only -a needs the package
    from . import rbd

    files = catalog.disk_data_files(chain_dir, disk)
    if not files:
        raise ValueError(f"no full backup of disk [{disk}] in [{chain_dir}]")
    if until is None:
        return files
    if ident := rbd.diff_ident(until):
        # A differential adds to its point, whatever was backed up since.
        point = int(ident.split("-")[0])
        files = catalog.disk_data_files(
            chain_dir, disk, until=f"{rbd.POINT_NAME}.{point}"
        )
        if (
            until == f"{disk}.diff.{rbd.POINT_NAME}.{ident}.data"
            and len(files) == point + 1
            and (chain_dir / until).is_file()
        ):
            return [*files, chain_dir / until]
    elif until.endswith(".data"):
        names = [f.name for f in files]
        if until in names:
            return files[: names.index(until) + 1]
    elif until == f"{rbd.POINT_NAME}.0":
        return files[:1]
    else:
        files = catalog.disk_data_files(chain_dir, disk, until=until)
        if files[-1].name.endswith(f".inc.{until}.data"):
            return files
    raise ValueError(f"unable to find [{until}] in backup sequence")


def _log(level: str, message: str) -> None:
    print(json.dumps({"level": level, "module": "rbdmap", "message": message}))
    sys.stdout.flush()


def _wait_listening(server: subprocess.Popen[bytes], port: int) -> bool:
    """True once nbdkit accepts connections; False when it exited instead."""
    while server.poll() is None:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return True
        except OSError:
            time.sleep(0.1)
    return False


def main(args: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "-f",
        "--file",
        required=True,
        help="diff files, comma-separated; with -a, the chain folder",
    )
    parser.add_argument("-a", "--auto", action="store_true", help="find the files")
    parser.add_argument("--disk", help="with -a: the disk to map")
    parser.add_argument(
        "-u", "--until", help="with -a: end at this restore point or data file"
    )
    parser.add_argument("-d", "--device", required=True)
    parser.add_argument("-p", "--port", required=True, type=int)
    opts = parser.parse_args(args)
    if opts.auto != (opts.disk is not None) or (opts.until and not opts.auto):
        parser.error("-a takes --disk; --disk and --until take -a")
    files = opts.file.split(",")
    if opts.auto:
        try:
            found = _sequence(pathlib.Path(opts.file), opts.disk, opts.until)
        except ValueError as exc:
            _log("ERROR", str(exc))
            return 1
        files = [str(f) for f in found]
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # run the finally
    server = subprocess.Popen(
        [
            "nbdkit",
            "--foreground",
            "--exit-with-parent",
            "--ipaddr=127.0.0.1",
            f"--port={opts.port}",
            # One thread: the plugin holds Python's lock, more threads only
            # contend for it.
            "--threads=1",
            "--filter=cow",
            "python",
            str(_HERE / "rbdmap_plugin.py"),
            f"rbddiff={_HERE / 'rbddiff.py'}",
            *(f"file={name}" for name in files),
            # Copy up 4 KiB at a time, not 64 KiB, for each small read.
            "cow-block-size=4096",
        ]
    )
    connected = False
    try:
        if not _wait_listening(server, opts.port):
            _log("ERROR", f"nbdkit exited with code {server.returncode}")
            return 1
        connect = ["qemu-nbd", "--connect", opts.device, "--format=raw"]
        connected = (
            subprocess.run([*connect, f"nbd://127.0.0.1:{opts.port}"]).returncode == 0
        )
        if not connected:
            _log("ERROR", f"qemu-nbd could not connect {opts.device}")
            return 1
        _log("INFO", f"{DONE} to [{opts.device}]")
        return server.wait()
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)  # a second one can't cut this
        if connected:
            subprocess.run(["qemu-nbd", "--disconnect", opts.device])
        server.terminate()


if __name__ == "__main__":
    sys.exit(main())
