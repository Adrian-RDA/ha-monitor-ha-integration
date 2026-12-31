"""Opt-in Connections v1 reporting, separate from the Security v1 report."""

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
from .connection_observer import ConnectionObserver
from .const import (
    CONF_AGENT_TOKEN,
    CONF_CONNECTIONS_ENABLED,
    CONF_ENABLED,
    CONNECTIONS_INTERVAL,
    CONNECTIONS_PROCESS_INTERVAL,
    MAX_CONNECTIONS_BODY_BYTES,
)
from .health import HealthUploader

if TYPE_CHECKING:
    from . import AgentConfigEntry
    from .sender import HeartbeatSender


def fit_connections_report(
    report: dict[str, Any], instance_id: str, max_bytes: int
) -> dict[str, Any]:
    """Drop the destinations seen longest ago, visibly, until the request fits."""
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
    while size > max_bytes - 64 and exported["items"]:
        size -= len(encode_payload(exported["items"].pop())) + 1
        exported["coverage"] = "partial"
    return exported


class ConnectionsUploader(HealthUploader):
    """Same worker mechanics with separate state, quota and endpoint."""

    issue_translation_key = "connections_blocked"
    fit = staticmethod(fit_connections_report)

    def __init__(self, hass, entry, heartbeat) -> None:
        super().__init__(hass, entry, heartbeat)
        self.max_body_bytes = MAX_CONNECTIONS_BODY_BYTES

    @property
    def enabled(self) -> bool:
        return self.entry.options.get(CONF_ENABLED, True) and self.entry.options.get(
            CONF_CONNECTIONS_ENABLED, False
        )

    async def _async_upload(self, body: bytes) -> datetime:
        return await self.heartbeat.client.async_connections(
            body, self.entry.data[CONF_AGENT_TOKEN]
        )


class ConnectionsCoordinator:
    """Observe from setup on; evaluate every minute and report every 5 minutes."""

    def __init__(
        self, hass: HomeAssistant, entry: AgentConfigEntry, heartbeat: HeartbeatSender
    ) -> None:
        self.hass, self.entry = hass, entry
        self.uploader = ConnectionsUploader(hass, entry, heartbeat)
        self.observer = ConnectionObserver(hass)
        self.data: dict[str, Any] | None = None
        self._next_report: datetime | None = None
        self._unsubscribe = None
        self._start_listener = None
        self._task: asyncio.Task | None = None
        self._stopped = False
        entry.async_on_unload(self.async_stop)

    @property
    def enabled(self) -> bool:
        return self.entry.options.get(CONF_CONNECTIONS_ENABLED, False)

    @callback
    def async_start(self) -> None:
        if not self.enabled or self._stopped or self._start_listener is not None:
            return
        self.observer.start()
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
            timedelta(seconds=CONNECTIONS_PROCESS_INTERVAL),
            cancel_on_shutdown=True,
        )
        self._tick(dt_util.utcnow())
        self.uploader.async_start()

    @callback
    def _tick(self, _now: datetime) -> None:
        if self._stopped or self._task is not None and not self._task.done():
            return
        now = dt_util.utcnow()
        report = self._next_report is None or now >= self._next_report
        if report:
            # Half an interval of tolerance keeps timer jitter from skipping a report.
            self._next_report = now + timedelta(
                seconds=CONNECTIONS_INTERVAL - CONNECTIONS_PROCESS_INTERVAL / 2
            )
        self._task = self.entry.async_create_background_task(
            self.hass,
            self.async_collect() if report else self._async_process(),
            "HA Monitor connection collection",
            eager_start=False,
        )

    async def _async_process(self) -> None:
        # Never log the exception: it could name a destination.
        with suppress(Exception):
            await self.observer.async_process()

    async def async_collect(self) -> None:
        if self._stopped or not self.enabled:
            return
        try:
            observed, section = await self.observer.async_collect()
        except Exception:
            observed = dt_util.utcnow()
            section = {
                "coverage": "unavailable",
                "observing_since": None,
                "total": None,
                "items": [],
            }
        report = {
            "report_id": str(uuid4()),
            "observed_at": observed.isoformat(),
            **section,
        }
        self.data = report
        try:
            await self.uploader.async_observed(report)
        except Exception:
            self.uploader._block("collection_export_failed")

    async def async_stop(self) -> None:
        self._stopped = True
        for unsubscribe in (self._unsubscribe, self._start_listener):
            if unsubscribe is not None:
                unsubscribe()
        self._unsubscribe = self._start_listener = None
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self.observer.stop()
        await self.uploader.async_stop()
