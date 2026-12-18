"""Map one disk of an RBD chain to an NBD block device.

The counterpart of `virtnbdmap` for chains written by the RBD engine: nbdkit
serves the chain's diff files through `rbdmap_plugin.py` (nothing is copied),
its copy-on-write filter takes the writes a mount makes, and `qemu-nbd` binds
the export to `/dev/nbdN`. Runs until signalled, like `virtnbdmap`, and logs
the same "Done mapping" record once the device is usable.

    python rbdmap.py -f vda.full.data,vda.inc.ncbackup.1.data -d /dev/nbd0 -p 10900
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


def argv(files: list[pathlib.Path], device: str, port: int) -> list[str]:
    """The command that maps `files` (one disk, the full first) to `device`."""
    listing = ",".join(str(f) for f in files)
    # By path: this file imports nothing from the package.
    return [sys.executable, __file__, "-f", listing, "-d", device, "-p", str(port)]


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
        "-f", "--file", required=True, help="diff files, comma-separated"
    )
    parser.add_argument("-d", "--device", required=True)
    parser.add_argument("-p", "--port", required=True, type=int)
    opts = parser.parse_args(args)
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
            *(f"file={name}" for name in opts.file.split(",")),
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
