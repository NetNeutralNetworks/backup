"""Provider-based alerts for failed backups, driven by `AppConfig.notifications`.

No-op when notifications are disabled or unconfigured. The first (and currently
only) provider is **Jira Service Management** — the successor to OpsGenie — via
its Ops integration-events API with `GenieKey` auth. New providers drop in by
adding a branch keyed on the provider `type`.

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
    NotificationProvider,
)

logger = logging.getLogger(__name__)

_TIMEOUT = 10.0

# JSM Ops integration-events "create alert" endpoint. A single global host
# (GenieKey auth); the integration key identifies the site/region, so there is
# no regional host. https://developer.atlassian.com/cloud/jira/service-desk-ops/
# rest/v1/api-group-integration-events/
_JSM_ALERTS_URL = "https://api.atlassian.com/jsm/ops/integration/v2/alerts"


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
        self,
        message: str,
        description: str | None = None,
        priority: str = "P3",
        alias: str | None = None,
    ) -> bool:
        """Send a failure alert. Returns True on delivery, False otherwise.

        `alias` (when set) de-duplicates alerts at the provider: repeated alerts
        with the same alias update the one open alert instead of creating new.
        """
        provider = self._provider()
        if provider is None:
            logger.debug("notifications: disabled; alert '%s' dropped", message)
            return False
        try:
            return await self._deliver_alert(
                provider, message, description, priority, alias
            )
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
        alias: str | None,
    ) -> bool:
        if isinstance(provider, JiraServiceManagementConfig):
            return await self._jsm_alert(
                provider, message, description, priority, alias
            )
        raise NotImplementedError(f"unsupported notification provider: {provider!r}")

    # ---- Jira Service Management (OpsGenie-compatible) ---------------------

    async def _jsm_alert(
        self,
        provider: JiraServiceManagementConfig,
        message: str,
        description: str | None,
        priority: str,
        alias: str | None,
    ) -> bool:
        url = _JSM_ALERTS_URL
        payload: dict[str, str] = {"message": message, "priority": priority}
        if description is not None:
            payload["description"] = description
        if alias is not None:
            payload["alias"] = alias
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
