"""nbdkit Python plugin: serve one disk of an RBD chain, read-only.

Started by `rbdmap.py`. Parameters: `rbddiff=<path of rbddiff.py>` and one
`file=<diff file>` per chain file, oldest first. Runs in nbdkit's interpreter,
not the service's, so it imports nothing from the package.
"""

import importlib.util
import sys

import nbdkit

API_VERSION = 2

_params: dict[str, list[str]] = {"rbddiff": [], "file": []}
_image = None


def config(key, value):
    if key not in _params:
        raise RuntimeError(f"unknown parameter {key!r}")
    _params[key].append(value)


def config_complete():
    global _image
    if len(_params["rbddiff"]) != 1 or not _params["file"]:
        raise RuntimeError("need rbddiff=<path> and at least one file=<path>")
    spec = importlib.util.spec_from_file_location("rbddiff", _params["rbddiff"][0])
    module = importlib.util.module_from_spec(spec)
    sys.modules["rbddiff"] = module  # dataclasses resolve their module by name
    spec.loader.exec_module(module)
    _image = module.ChainImage(_params["file"])


def thread_model():
    return nbdkit.THREAD_MODEL_PARALLEL  # reads are positional (os.pread)


def open(readonly):
    return 0


def get_size(handle):
    return _image.size


def pread(handle, buf, offset, flags):
    buf[:] = _image.pread(offset, len(buf))
