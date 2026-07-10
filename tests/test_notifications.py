import asyncio

from nc_backup import notifications
from nc_backup.config import AppConfig
from nc_backup.notifications import Notifier


class _FakeResponse:
    def __init__(self, status_code=200):
        self.status_code = status_code

    @property
    def is_success(self):
        return 200 <= self.status_code < 300


class _FakeClient:
    """Stand-in for httpx.AsyncClient recording calls into `calls`."""

    def __init__(self, calls, status=200, **_):
        self._calls = calls
        self._status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, *, headers=None, json=None):
        self._calls.append(("POST", url, headers, json))
        return _FakeResponse(self._status)

    async def get(self, url, *, headers=None):
        self._calls.append(("GET", url, headers, None))
        return _FakeResponse(self._status)


def _patch_httpx(monkeypatch, calls, status=200):
    monkeypatch.setattr(
        notifications.httpx,
        "AsyncClient",
        lambda **kw: _FakeClient(calls, status=status),
    )


def _enabled_config():
    return AppConfig(
        notifications={
            "enabled": True,
            "provider": {
                "type": "jira_service_management",
                "api_key": "secret-key",
                "region": "eu",
                "heartbeat_name": "nc-backup-hb",
            },
        }
    )


def test_disabled_notifier_is_a_noop(monkeypatch):
    calls = []
    _patch_httpx(monkeypatch, calls)
    notifier = Notifier(lambda: AppConfig())  # notifications disabled by default
    assert notifier.enabled is False
    assert asyncio.run(notifier.alert("boom")) is False
    assert asyncio.run(notifier.heartbeat(now="t")) is False
    assert calls == []  # never touched the network


def test_jsm_alert_hits_regional_endpoint_with_geniekey(monkeypatch):
    calls = []
    _patch_httpx(monkeypatch, calls)
    notifier = Notifier(_enabled_config)
    assert notifier.enabled is True
    assert asyncio.run(notifier.alert("backup failed", "details", priority="P2")) is True
    (method, url, headers, body), = calls
    assert method == "POST"
    assert url == "https://api.eu.opsgenie.com/v2/alerts"
    assert headers["Authorization"] == "GenieKey secret-key"
    assert body == {"message": "backup failed", "description": "details", "priority": "P2"}


def test_heartbeat_records_last_heartbeat(monkeypatch):
    calls = []
    _patch_httpx(monkeypatch, calls)
    notifier = Notifier(_enabled_config)
    assert asyncio.run(notifier.heartbeat(now="2026-07-10T00:00:00+00:00")) is True
    assert notifier.last_heartbeat == "2026-07-10T00:00:00+00:00"
    (method, url, _headers, _body), = calls
    assert method == "GET"
    assert url == "https://api.eu.opsgenie.com/v2/heartbeats/nc-backup-hb/ping"


def test_alert_swallows_http_errors(monkeypatch):
    calls = []
    _patch_httpx(monkeypatch, calls, status=500)
    notifier = Notifier(_enabled_config)
    assert asyncio.run(notifier.alert("boom")) is False  # rejected, not raised
