"""nc_backup.cron: what the web UI shows of a cron expression."""

import datetime

from nc_backup import cron
from nc_backup.cron import CronItem, preview

NOW = datetime.datetime(2026, 12, 19, 13, 7, tzinfo=datetime.UTC)  # a Saturday


def _p(expr, **kw):
    return preview(CronItem(expr=expr, **kw), NOW)


def test_labels():
    for expr, short, description in (
        ("0 2 * * *", "daily", "at 02:00 UTC, every day"),
        ("0 1 * * mon-fri", "weekdays", "at 01:00 UTC, on Mon, Tue, Wed, Thu, Fri"),
        ("0 1 * * sat,sun", "weekends", "at 01:00 UTC, on Sun, Sat"),
        (
            "0 1 * * fri-mon",
            "every Sun, Mon, Fri, Sat",
            "at 01:00 UTC, on Sun, Mon, Fri, Sat",
        ),
        ("0 1 * * mon#4", "every 4th Mon", "at 01:00 UTC, on the 4th Mon"),
        ("0 1 * * L5", "every last Fri", "at 01:00 UTC, on the last Fri"),
        (
            "0 1 * * 5-1#1",
            "every 1st Sun, 1st Mon, 1st Fri, 1st Sat",
            "at 01:00 UTC, on the 1st Sun, 1st Mon, 1st Fri, 1st Sat",
        ),
        ("0 1 * jan mon", "every Mon in Jan", "at 01:00 UTC, on Mon, in Jan"),
        (
            "0 1 * jan,jul mon#2",
            "every 2nd Mon in Jan, Jul",
            "at 01:00 UTC, on the 2nd Mon, in Jan, Jul",
        ),
        (
            "0 2 1,15 * *",
            "monthly (1st, 15th)",
            "at 02:00 UTC, on day 1, 15 of the month",
        ),
        ("0 1 L * *", "monthly (last)", "at 01:00 UTC, on the last day of the month"),
        ("0 1 * jan,jul *", "daily in Jan, Jul", "at 01:00 UTC, in Jan, Jul"),
        ("*/15 * * * *", "daily", "at minute 0, 15, 30, 45 of every hour, every day"),
        ("0 1 15W * *", "0 1 15W * *", "0 1 15W * *"),  # no words for W
    ):
        got = _p(expr)
        assert (got["short"], got["description"]) == (short, description), expr


def test_run_times_and_picker():
    got = _p("30 2 * * sat,sun", count=2)
    assert got["next"] == ["2026-12-20T02:30:00+00:00", "2026-12-26T02:30:00+00:00"]
    assert got["picker"] == {"time": "02:30", "dom": None, "dow": [0, 6]}
    since = datetime.datetime(2026, 12, 17, tzinfo=datetime.UTC)
    assert (
        _p("0 1 * * *", after=since, count=2)["next"][0] == "2026-12-17T01:00:00+00:00"
    )
    rotation = _p("0 0 1 * *", kind="rotation", prev=True)
    assert rotation["prev"] == "2026-12-01T00:00:00+00:00"
    for custom in ("0 1 * * mon#4", "0 1,13 * * *", "0 1 * jan *", "0 1 L * *"):
        assert _p(custom)["picker"] is None, custom


def test_errors_are_the_validators():
    assert "one-value range" in _p("0 1 * * mon-mon")["error"]
    assert "never fires" in _p("0 1 31 2 *")["error"]
    assert "5 fields" in _p("0 1 * * * 30", kind="schedule")["error"]
    assert "error" not in _p("0 1 * * * 30", kind="rotation")
    assert "year" in _p("0 1 1 1 * 0 2027")["error"]


def test_every_weekday_by_number_is_not_daily():
    got = _p("0 1 * * 0-6#1")
    assert got["short"].startswith("every 1st Sun, 1st Mon")
    assert got["next"][0] == "2027-01-01T01:00:00+00:00"


def test_a_bad_item_is_its_own_error(monkeypatch):
    assert "1024" in preview({"expr": "0 1 * * " + "mon," * 300 + "mon"}, NOW)["error"]
    assert "10" in preview({"expr": "0 1 * * *", "count": 11}, NOW)["error"]
    assert "error" in preview("0 1 * * *", NOW)
    # Runs that end: fewer than asked for, or none before now.
    monkeypatch.setattr(cron, "validate_cron", lambda expr: expr)
    assert "error" in _p("0 1 1 1 * 0 2027")
    assert "error" in _p("0 1 1 1 * 0 2027", count=0, prev=True)
