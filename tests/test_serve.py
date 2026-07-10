import pytest

from nc_backup.serve import serve


def test_serve_exits_on_invalid_config(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("bogus_top_key: true\n")
    with pytest.raises(SystemExit) as excinfo:
        serve(bad)
    assert excinfo.value.code == 1
