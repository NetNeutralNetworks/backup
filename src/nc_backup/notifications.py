"""Provider-based alerts for failed backups, driven by `AppConfig.notifications`.

No-op when notifications are disabled or unconfigured. The first (and currently
only) provider is **Jira Service Management** — the successor to OpsGenie — which
reuses the OpsGenie-compatible alerts REST endpoint with `GenieKey` auth. New
providers drop in by adding a branch keyed on the provider `type`.

Calls are made with `httpx` and are best-effort: a delivery failure is logged
and swallowed (a backup must never fail because an alert couldn't be sent).
"""

from __future__ import annotations

import logging
from collections.abc import Callable

import httpx2 as httpx

from .config import (
    AppConfig,
    JiraServiceManagementConfig,
    JsmRegion,
    NotificationProvider,
)

logger = logging.getLogger(__name__)

_TIMEOUT = 10.0

# JSM Operations reuses the OpsGenie alert API surface (same /v2/alerts path and
# GenieKey auth); the region selects the JSM host.
_JSM_BASE_URL: dict[JsmRegion, str] = {
    JsmRegion.US: "https://api.atlassian.com",
    JsmRegion.EU: "https://api.eu.atlassian.com",
}


class Notifier:
    """Sends failure alerts via the configured provider (or no-ops when off)."""

    def __init__(self, config_getter: Callable[[], AppConfig]) -> None:
        self._config = config_getter

    def _provider(self) -> NotificationProvider | None:
        cfg = self._config()
        if not cfg.config.notifications.enabled:
            return None
        return cfg.config.notifications.provider

    @property
    def enabled(self) -> bool:
        return self._provider() is not None

    async def alert(
        self, message: str, description: str | None = None, priority: str = "P3"
    ) -> bool:
        """Send a failure alert. Returns True on delivery, False otherwise."""
        provider = self._provider()
        if provider is None:
            logger.debug("notifications: disabled; alert '%s' dropped", message)
            return False
        try:
            return await self._deliver_alert(provider, message, description, priority)
        except Exception:  # never let a notification failure escape
            logger.exception("notifications: failed to send alert '%s'", message)
            return False

    # ---- provider dispatch -------------------------------------------------

    async def _deliver_alert(
        self,
        provider: NotificationProvider,
        message: str,
        description: str | None,
        priority: str,
    ) -> bool:
        if isinstance(provider, JiraServiceManagementConfig):
            return await self._jsm_alert(provider, message, description, priority)
        raise NotImplementedError(f"unsupported notification provider: {provider!r}")

    # ---- Jira Service Management (OpsGenie-compatible) ---------------------

    async def _jsm_alert(
        self,
        provider: JiraServiceManagementConfig,
        message: str,
        description: str | None,
        priority: str,
    ) -> bool:
        url = f"{_JSM_BASE_URL[provider.region]}/v2/alerts"
        payload: dict[str, str] = {"message": message, "priority": priority}
        if description is not None:
            payload["description"] = description
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            resp = await client.post(
                url,
                headers={"Authorization": f"GenieKey {provider.api_key}"},
                json=payload,
            )
        if resp.is_success:
            logger.info("notifications: alert sent (%s)", message)
            return True
        logger.warning("notifications: alert rejected (HTTP %s)", resp.status_code)
        return False
