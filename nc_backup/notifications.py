"""Provider-based failure alerts + heartbeat, driven by `AppConfig.notifications`.

No-op when notifications are disabled or unconfigured. The first (and currently
only) provider is **Jira Service Management** — the successor to OpsGenie — which
reuses the OpsGenie-compatible alerts/heartbeat REST endpoints with `GenieKey`
auth. New providers drop in by adding a branch keyed on the provider `type`.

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

# JSM Operations reuses the OpsGenie alert/heartbeat API surface; the region
# selects the endpoint (matching the legacy OpsGenie base URLs).
_JSM_BASE_URL: dict[JsmRegion, str] = {
    JsmRegion.US: "https://api.opsgenie.com",
    JsmRegion.EU: "https://api.eu.opsgenie.com",
}


class Notifier:
    """Sends alerts/heartbeats via the configured provider (or no-ops when off)."""

    def __init__(self, config_getter: Callable[[], AppConfig]) -> None:
        self._config = config_getter
        self.last_heartbeat: str | None = None  # ISO timestamp of the last successful ping

    def _provider(self) -> NotificationProvider | None:
        cfg = self._config()
        if not cfg.notifications.enabled:
            return None
        return cfg.notifications.provider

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

    async def heartbeat(self, now: str | None = None) -> bool:
        """Ping the provider's heartbeat (if configured). Records `last_heartbeat`."""
        provider = self._provider()
        if provider is None:
            return False
        try:
            sent = await self._deliver_heartbeat(provider)
        except Exception:
            logger.exception("notifications: heartbeat failed")
            return False
        if sent and now is not None:
            self.last_heartbeat = now
        return sent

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

    async def _deliver_heartbeat(self, provider: NotificationProvider) -> bool:
        if isinstance(provider, JiraServiceManagementConfig):
            return await self._jsm_heartbeat(provider)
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

    async def _jsm_heartbeat(self, provider: JiraServiceManagementConfig) -> bool:
        if not provider.heartbeat_name:
            logger.debug("notifications: no heartbeat_name configured; skipping ping")
            return False
        url = (
            f"{_JSM_BASE_URL[provider.region]}"
            f"/v2/heartbeats/{provider.heartbeat_name}/ping"
        )
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            resp = await client.get(
                url, headers={"Authorization": f"GenieKey {provider.api_key}"}
            )
        if resp.is_success:
            return True
        logger.warning("notifications: heartbeat rejected (HTTP %s)", resp.status_code)
        return False
