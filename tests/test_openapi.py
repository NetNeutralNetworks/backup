"""docs/openapi.api.yaml is the app's schema: regenerate it with
scripts/gen-openapi.py when a route or model changes."""

import importlib.util
import pathlib

_SCRIPT = pathlib.Path(__file__).parent.parent / "scripts" / "gen-openapi.py"


def test_the_checked_in_schema_matches_the_app(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("gen_openapi", _SCRIPT)
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    # The script sets this itself; set here so the test's end restores it.
    monkeypatch.setenv("NC_BACKUP_STATE_DIR", str(tmp_path))
    assert gen.render() == gen.DST.read_text(), "run scripts/gen-openapi.py"
