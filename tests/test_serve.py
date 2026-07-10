import logging
import os

import pytest

from nc_backup import config as cfgmod
from nc_backup.serve import _ensure_tls, _require_config_dir, serve


def test_serve_exits_on_invalid_config(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("bogus_top_key: true\n")
    with pytest.raises(SystemExit) as excinfo:
        serve(bad)
    assert excinfo.value.code == 1


def test_require_config_dir_creates_missing_dir(tmp_path):
    cfg = tmp_path / "sub" / "dir" / "config.yaml"
    _require_config_dir(cfg, logging.getLogger("test"))  # no raise
    assert cfg.parent.is_dir()


def test_require_config_dir_exits_when_not_writable(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("filesystem permission bits don't apply to root")
    d = tmp_path / "ro"
    d.mkdir()
    d.chmod(0o500)  # r-x, no write
    try:
        with pytest.raises(SystemExit) as excinfo:
            _require_config_dir(d / "config.yaml", logging.getLogger("test"))
        assert excinfo.value.code == 1
    finally:
        d.chmod(0o700)  # let pytest clean up


def test_ensure_tls_creates_missing_config(tmp_path):
    # First boot with no config: bootstrap creates it with the resolved TLS paths.
    cfg = cfgmod.AppConfig(api={"tls": {"dir": str(tmp_path / "tls")}})
    config_path = tmp_path / "config.yaml"
    _ensure_tls(cfg, config_path, logging.getLogger("test"))
    assert config_path.exists()
    assert cfg.api.tls.complete
    assert cfgmod.load_config(config_path).api.tls.ca is not None


def test_ensure_tls_persists_and_preserves_vms(tmp_path):
    # An existing config keeps its clusters/VMs and gains the TLS paths.
    config_path = tmp_path / "config.yaml"
    cfgmod.save_config(
        cfgmod.AppConfig(
            backup={"dir": "/var/lib/nc-backup"},
            api={"tls": {"dir": str(tmp_path / "tls")}},
            clusters=[{"name": "lab", "vms": [{"uuid": "u-1", "type": "auto"}]}],
        ),
        config_path,
    )
    cfg = cfgmod.load_config(config_path)
    _ensure_tls(cfg, config_path, logging.getLogger("test"))
    reloaded = cfgmod.load_config(config_path)
    assert len(reloaded.clusters[0].vms) == 1  # VMs preserved
    assert reloaded.api.tls.ca is not None  # TLS paths persisted
