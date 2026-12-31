"""Opt-in Security v1 observations, separate from Health and Monitoring."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from copy import deepcopy
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from .client import encode_payload
from .const import (
    CONF_AGENT_TOKEN,
    CONF_ENABLED,
    CONF_INSTANCE_ID,
    CONF_SECURITY_NAMES,
    CONF_SECURITY_SECTIONS,
    MAX_SECURITY_BODY_BYTES,
    SECURITY_INTERVAL,
    SECURITY_SECTIONS,
)
from .health import HealthUploader
from .security_collectors import (
    FailedLoginObserver,
    collect_configuration,
    collect_ip_bans,
    collect_tokens,
    collect_users,
    neutral_section,
)

if TYPE_CHECKING:
    from . import AgentConfigEntry
    from .sender import HeartbeatSender


def fit_security_report(
    report: dict[str, Any], instance_id: str, max_bytes: int
) -> dict[str, Any]:
    """Drop trailing records, visibly, until the encoded request fits."""
    exported = deepcopy(report)
    size = len(
        encode_payload(
            {
                "schema_version": 1,
                "instance_id": instance_id,
                "sent_at": "9999-12-31T23:59:59.999999+00:00",
                "report": exported,
            }
        )
    )
    # Totals and coverage may grow by a few bytes when a section becomes partial.
    limit = max_bytes - 64
    for section in ("tokens", "users", "ip_bans", "failed_logins"):
        while size > limit and exported[section]["items"]:
            size -= len(encode_payload(exported[section]["items"].pop())) + 1
            exported[section]["coverage"] = "partial"
    return exported


class SecurityUploader(HealthUploader):
    """Same worker mechanics with separate state, quota and endpoint."""

    issue_translation_key = "security_blocked"
    fit = staticmethod(fit_security_report)

    def __init__(self, hass, entry, heartbeat) -> None:
        super().__init__(hass, entry, heartbeat)
        self.max_body_bytes = MAX_SECURITY_BODY_BYTES

    @property
    def enabled(self) -> bool:
        return self.entry.options.get(CONF_ENABLED, True) and bool(
            self.entry.options.get(CONF_SECURITY_SECTIONS)
        )

    async def _async_upload(self, body: bytes) -> datetime:
        return await self.heartbeat.client.async_security(
            body, self.entry.data[CONF_AGENT_TOKEN]
        )


class SecurityCoordinator:
    """Observe rejected logins immediately; report approved sections every 5 min."""

    def __init__(
        self, hass: HomeAssistant, entry: AgentConfigEntry, heartbeat: HeartbeatSender
    ) -> None:
        self.hass, self.entry = hass, entry
        self.uploader = SecurityUploader(hass, entry, heartbeat)
        self.failed_logins = FailedLoginObserver()
        self.data: dict[str, Any] | None = None
        self._unsubscribe = None
        self._start_listener = None
        self._task: asyncio.Task | None = None
        self._stopped = False
        entry.async_on_unload(self.async_stop)

    @property
    def sections(self) -> list[str]:
        """Each section is approved on its own; none is approved by default."""
        return self.entry.options.get(CONF_SECURITY_SECTIONS, [])

    @callback
    def async_start(self) -> None:
        if not self.sections or self._stopped or self._start_listener is not None:
            return
        if "failed_logins" in self.sections:
            self.failed_logins.start()
        self._start_listener = async_at_started(self.hass, self._at_started)

    @callback
    def _at_started(self, _hass: HomeAssistant) -> None:
        if (
            self._stopped
            or self.hass.state is not CoreState.running
            or self._unsubscribe is not None
        ):
            return
        self._unsubscribe = async_track_time_interval(
            self.hass,
            self._tick,
            timedelta(seconds=SECURITY_INTERVAL),
            cancel_on_shutdown=True,
        )
        self._tick(dt_util.utcnow())
        self.uploader.async_start()

    @callback
    def _tick(self, _now: datetime) -> None:
        if self._stopped or self._task is not None and not self._task.done():
            return
        self._task = self.entry.async_create_background_task(
            self.hass,
            self.async_collect(),
            "HA Monitor security collection",
            eager_start=False,
        )

    async def _async_section(self, section: str, observed_at: datetime) -> Any:
        instance = self.entry.data[CONF_INSTANCE_ID]
        names = self.entry.options.get(CONF_SECURITY_NAMES, False)
        match section:
            case "failed_logins":
                return self.failed_logins.collect(observed_at)
            case "ip_bans":
                return collect_ip_bans(self.hass, observed_at)
            case "tokens":
                return await collect_tokens(
                    self.hass, instance, observed_at, include_names=names
                )
            case "users":
                return await collect_users(self.hass, instance, include_names=names)
        return collect_configuration(self.hass)

    async def async_collect(self) -> None:
        if self._stopped or not self.sections:
            return
        observed = dt_util.utcnow()
        report: dict[str, Any] = {
            "report_id": str(uuid4()),
            "observed_at": observed.isoformat(),
        }
        for section in SECURITY_SECTIONS:
            if section not in self.sections:
                report[section] = neutral_section(section, "unsupported")
                continue
            try:
                report[section] = await self._async_section(section, observed)
            except Exception:
                # Never log the exception: auth internals may carry personal data.
                report[section] = neutral_section(section, "unavailable")
        self.data = report
        try:
            await self.uploader.async_observed(report)
        except Exception:
            self.uploader._block("collection_export_failed")

    async def async_stop(self) -> None:
        self._stopped = True
        self.failed_logins.stop()
        for unsubscribe in (self._unsubscribe, self._start_listener):
            if unsubscribe is not None:
                unsubscribe()
        self._unsubscribe = self._start_listener = None
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self.uploader.async_stop()
