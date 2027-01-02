"""Opt-in orders of the monitor: install updates and run a few fixed actions.

Switching categories on is the consent. An order can only name an update that Home
Assistant offers itself, in exactly that version, or a restart that a finished update
is waiting for. Actions are a backup, a restart and reloading one integration, each with
a consent of its own. Every limit is checked here, so a compromised monitor cannot widen them.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
import random
import re
from typing import TYPE_CHECKING, Any

from awesomeversion import AwesomeVersion, AwesomeVersionException
from homeassistant.components.backup.const import DATA_MANAGER
from homeassistant.components.homeassistant.const import (
    DOMAIN as HOMEASSISTANT_DOMAIN,
)
from homeassistant.components.homeassistant.const import (
    SERVICE_HOMEASSISTANT_RESTART,
)
from homeassistant.components.update import UpdateEntityFeature
from homeassistant.components.update.const import DATA_COMPONENT
from homeassistant.config_entries import (
    SOURCE_IGNORE,
    ConfigEntry,
    ConfigEntryState,
)
from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

try:
    from homeassistant.helpers import system_state
except ImportError:  # Older releases of Home Assistant
    system_state = None

from .client import (
    ACTION_PREFIX,
    RESTART_KEY,
    AgentError,
    AuthenticationError,
    PatchReply,
    ProtocolError,
    TransportError,
    encode_payload,
)
from .const import (
    ACTIONS,
    BACKOFF_CAP,
    CONF_ACTIONS,
    CONF_AGENT_TOKEN,
    CONF_ENABLED,
    CONF_HEALTH_NAMES,
    CONF_INSTANCE_ID,
    CONF_PATCH_CATEGORIES,
    CONF_PATCH_LARGE,
    CONF_PATCH_RESTART,
    DOMAIN,
    MAX_PATCH_BODY_BYTES,
    PATCH_CATEGORIES,
    PATCH_INTERVAL,
    SCHEMA_VERSION,
)
from .health_collectors import approved_name, source_key
from .release_posts import ReleasePosts, months_between
from .updates import UpdateObservation, collect_update_inventory
from .versions import LARGE, version_step

if TYPE_CHECKING:
    from . import AgentConfigEntry
    from .sender import HeartbeatSender

_LOGGER = logging.getLogger(__name__)

MAX_OFFERS = 200
MAX_PER_DAY = 10
MAX_ACTIONS_PER_DAY = 30
MAX_RELOADABLE = 256
# A reload that hangs continues, but must not keep other orders waiting forever.
RELOAD_SECONDS = 300
MAX_REMEMBERED = 100
# Several updates in one maintenance window share one backup.
BACKUP_REUSE = timedelta(hours=6)
# Requests in a row stay within the budget of the monitor, whoever asks for them.
REQUEST_GAP = 2
# How long the new version may take to show up, e.g. while a device restarts.
VERIFY_SECONDS = 1800
VERIFY_POLL_SECONDS = 5
# Release notes come from the internet; a few per round are enough.
NOTES_PER_ROUND = 5
NOTES_TIMEOUT = 10

_BREAKING = re.compile(
    r"\bbreaking\b|\bbackwards?[ -]incompatib|\bnot backwards?[ -]compatib",
    re.IGNORECASE,
)
_KEY = re.compile(r"update\.[a-z0-9_]{1,240}")
_RUNNING: HassKey[dict[str, PatchRun]] = HassKey(f"{DOMAIN}_patch_runs")


def patch_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """The memory which prevents that an order runs twice."""
    return Store(
        hass, 1, f"{DOMAIN}.{entry_id}.patches", private=True, atomic_writes=True
    )


def _time(value: Any) -> datetime | None:
    return dt_util.parse_datetime(value) if isinstance(value, str) else None


class Refused(Exception):
    """A fixed code explaining why nothing was installed."""


@dataclass(frozen=True, slots=True)
class Offer:
    """One update that may be ordered."""

    record: UpdateObservation
    features: int
    release_url: str | None

    @property
    def step(self) -> str:
        return version_step(
            self.record.category,
            self.record.installed_version,
            self.record.latest_version,
        )


class PatchRun:
    """The current order. It outlives a reload of the config entry."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self.hass = hass
        self.store = patch_store(hass, entry_id)
        self.order: dict[str, Any] | None = None
        self.started: list[str] = []
        self.actions: list[str] = []
        self.done: list[str] = []
        self.backup_at: str | None = None
        # Kept in memory only: a restart is what clears it.
        self.restart_pending = False
        self.task: asyncio.Task[None] | None = None
        self.changed = asyncio.Event()

    async def async_load(self) -> None:
        data = await self.store.async_load()
        if data is None:
            return
        self.order = data["order"]
        self.started = data["started"]
        # Missing in files written before 0.13.0.
        self.actions = data.get("actions", [])
        self.done = data["done"]
        self.backup_at = data["backup_at"]

    async def async_save(self) -> None:
        await self.store.async_save(
            {
                "order": self.order,
                "started": self.started,
                "actions": self.actions,
                "done": self.done[-MAX_REMEMBERED:],
                "backup_at": self.backup_at,
            }
        )

    @property
    def state(self) -> str | None:
        return self.order["state"] if self.order else None

    @property
    def is_action(self) -> bool:
        return self.order is not None and self.order["key"].startswith(ACTION_PREFIX)

    def exhausted(self) -> bool:
        """Has the limit within 24 hours been reached? Actions have their own."""
        limit = dt_util.utcnow() - timedelta(days=1)
        starts = self.actions if self.is_action else self.started
        starts[:] = [
            value
            for value in starts
            if (time := _time(value)) is not None and time > limit
        ]
        return len(starts) >= (MAX_ACTIONS_PER_DAY if self.is_action else MAX_PER_DAY)

    def begin(self) -> None:
        assert self.order is not None
        self.order["state"] = "running"
        (self.actions if self.is_action else self.started).append(
            dt_util.utcnow().isoformat()
        )

    async def async_finish(self, state: str, code: str | None) -> None:
        """Record the result before the monitor hears about it."""
        assert self.order is not None
        current = self.hass.states.get(self.order["key"])
        self.order |= {
            "state": state,
            "code": code,
            "installed_version": current.attributes.get("installed_version")
            if current
            else None,
        }
        self.done.append(self.order["id"])
        if state == "succeeded" and self.order.get("restart_required"):
            self.restart_pending = True
        log = _LOGGER.info if state == "succeeded" else _LOGGER.warning
        log(
            "Order of the monitor %s: %s to %s%s",
            state,
            self.order["key"],
            self.order["to_version"],
            f" ({code})" if code else "",
        )
        try:
            await self.async_save()
        finally:
            self.changed.set()

    async def async_backup(self, *, reuse: bool = True) -> None:
        """Create a full backup, by default only if there is no recent one."""
        now = dt_util.utcnow()
        if (
            reuse
            and (last := _time(self.backup_at)) is not None
            and (timedelta() <= now - last < BACKUP_REUSE)
        ):
            return
        manager = self.hass.data.get(DATA_MANAGER)
        if manager is None:
            raise Refused("backup_not_configured")
        config = manager.config.data
        automatic = bool(config.create_backup.agent_ids)
        completed = config.last_completed_automatic_backup
        if (
            reuse
            and automatic
            and completed is not None
            and timedelta() <= now - completed < BACKUP_REUSE
        ):
            return
        if not automatic and not self.hass.services.has_service("backup", "create"):
            raise Refused("backup_not_configured")
        try:
            await self.hass.services.async_call(
                "backup", "create_automatic" if automatic else "create", blocking=True
            )
        except Exception as err:
            raise Refused("backup_failed") from err
        # An upload to a backup location can fail without an exception.
        if automatic and (
            (completed := config.last_completed_automatic_backup) is None
            or completed < now
        ):
            raise Refused("backup_failed")
        self.backup_at = dt_util.utcnow().isoformat()
        await self.async_save()

    async def async_execute(self, features: int, restart_required: bool) -> None:
        """Back up, install and verify. The record already says that it is running."""
        assert self.order is not None
        order = self.order
        data: dict[str, Any] = {"entity_id": order["key"]}
        try:
            if features & UpdateEntityFeature.BACKUP:
                data["backup"] = True
            else:
                await self.async_backup()
            # The offer may have changed while the backup was running.
            state = self.hass.states.get(order["key"])
            if (
                state is None
                or state.attributes.get("latest_version") != order["to_version"]
            ):
                raise Refused("version_changed")
        except Refused as err:
            await self.async_finish("failed", str(err))
            return
        if features & UpdateEntityFeature.SPECIFIC_VERSION:
            data["version"] = order["to_version"]
        error = None
        try:
            await self.hass.services.async_call("update", "install", data, True)
        except Exception as err:
            # The text can contain paths or addresses, so only the kind is kept.
            _LOGGER.debug("Update service failed: %s", type(err).__name__)
            error = "install_failed"
        order["restart_required"] = restart_required
        await self.async_verify(0 if error else VERIFY_SECONDS, error)

    async def async_order_backup(self) -> None:
        try:
            await self.async_backup(reuse=False)
        except Refused as err:
            await self.async_finish("failed", str(err))
        else:
            await self.async_finish("succeeded", None)

    async def async_reload(self, entry: ConfigEntry) -> None:
        """The state afterwards decides, not the end of the call."""
        task = self.hass.async_create_background_task(
            self.hass.config_entries.async_reload(entry.entry_id),
            "HA Monitor integration reload",
        )
        await asyncio.wait({task}, timeout=RELOAD_SECONDS)
        if not task.done():
            await self.async_finish("failed", "reload_timeout")
            return
        if (error := task.exception()) is not None:
            _LOGGER.debug("Reload failed: %s", type(error).__name__)
        if entry.state is ConfigEntryState.LOADED and error is None:
            await self.async_finish("succeeded", None)
        else:
            await self.async_finish("failed", "reload_failed")

    async def async_restart(self) -> None:
        """Home Assistant checks its configuration first and refuses if it is broken."""
        try:
            await self.hass.services.async_call(
                HOMEASSISTANT_DOMAIN, SERVICE_HOMEASSISTANT_RESTART, blocking=True
            )
        except Exception as err:
            _LOGGER.debug("Restart refused: %s", type(err).__name__)
        else:
            # The next start reports the success. This task ends with the process.
            await asyncio.sleep(VERIFY_SECONDS)
        await self.async_finish("failed", "restart_failed")

    async def async_verify(self, seconds: float, error: str | None = None) -> None:
        """Trust the installed version, not the end of the installation call."""
        assert self.order is not None
        end = self.hass.loop.time() + seconds
        while True:
            state = self.hass.states.get(self.order["key"])
            if (
                state is not None
                and state.attributes.get("installed_version")
                == self.order["to_version"]
            ):
                await self.async_finish("succeeded", None)
                return
            if self.hass.loop.time() >= end:
                await self.async_finish("failed", error or "version_unchanged")
                return
            await asyncio.sleep(VERIFY_POLL_SECONDS)

    @callback
    def run(self, target: Any, name: str) -> None:
        # Not bound to the config entry: a reload must not cancel an installation.
        self.task = self.hass.async_create_background_task(target, name)


class PatchCoordinator:
    """Ask for orders once a minute or when notified, check them, report the result."""

    def __init__(
        self, hass: HomeAssistant, entry: AgentConfigEntry, heartbeat: HeartbeatSender
    ) -> None:
        self.hass, self.entry, self.heartbeat = hass, entry, heartbeat
        self.status = "disabled"
        self.last_error: str | None = None
        self.last_contact: datetime | None = None
        self._run: PatchRun | None = None
        self._notes: dict[tuple[str, str], str] = {}
        self._posts = ReleasePosts(hass)
        self._start_listener = None
        self._task: asyncio.Task[None] | None = None
        self._stopped = False
        entry.async_on_unload(self.async_stop)

    @callback
    def notify(self) -> None:
        """The monitor has something to do. Ask now instead of within a minute."""
        if self._run is not None:
            self._run.changed.set()

    @property
    def categories(self) -> list[str]:
        chosen = self.entry.options.get(CONF_PATCH_CATEGORIES, [])
        return [category for category in PATCH_CATEGORIES if category in chosen]

    @property
    def large(self) -> bool:
        return self.entry.options.get(CONF_PATCH_LARGE, False)

    @property
    def restart(self) -> bool:
        return self.entry.options.get(CONF_PATCH_RESTART, False)

    @property
    def actions(self) -> list[str]:
        chosen = self.entry.options.get(CONF_ACTIONS, [])
        return [action for action in ACTIONS if action in chosen]

    @callback
    def reloadable(self) -> dict[str, ConfigEntry]:
        """Integrations that Home Assistant itself would offer to reload."""
        if "reload" not in self.actions:
            return {}
        instance_id = self.entry.data[CONF_INSTANCE_ID]
        entries = [
            entry
            for entry in self.hass.config_entries.async_entries()
            # Reloading itself would only interrupt the connection to the monitor.
            if entry.domain != DOMAIN
            and entry.disabled_by is None
            and entry.source != SOURCE_IGNORE
            and entry.state.recoverable
            and (entry.state is not ConfigEntryState.LOADED or entry.supports_unload)
        ]
        return {
            source_key(entry.entry_id, instance_id): entry
            for entry in entries[:MAX_RELOADABLE]
        }

    @property
    def restart_required(self) -> bool:
        """Is anything installed that only works after a restart?"""
        if self._run is not None and self._run.restart_pending:
            return True
        if system_state is not None and (
            system_state.async_get(self.hass).home_assistant_restart_required
        ):
            return True
        return any(
            domain in {"hacs", "marketplace"}
            and issue_id.startswith("restart_required_")
            for (domain, issue_id), issue in ir.async_get(self.hass).issues.items()
            if issue.active
        )

    @property
    def enabled(self) -> bool:
        return self.entry.options.get(CONF_ENABLED, True) and bool(
            self.categories or self.actions
        )

    @property
    def current(self) -> str | None:
        return self._run.state if self._run else None

    @callback
    def async_start(self) -> None:
        if not self.enabled:
            self._clear_issue()
        elif not self._stopped and self._start_listener is None:
            self.status = "waiting"
            self._start_listener = async_at_started(self.hass, self._at_started)

    @callback
    def _at_started(self, _hass: HomeAssistant) -> None:
        if (
            self._stopped
            or self._task is not None
            or self.hass.state is not CoreState.running
        ):
            return
        self._task = self.entry.async_create_background_task(
            self.hass, self._async_run(), "HA Monitor patch management"
        )

    @callback
    def _clear_issue(self) -> None:
        ir.async_delete_issue(self.hass, DOMAIN, f"patch_blocked_{self.entry.entry_id}")

    @callback
    def _block(self, reason: str) -> None:
        self.status, self.last_error = "blocked", reason
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"patch_blocked_{self.entry.entry_id}",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="patch_blocked",
            translation_placeholders={"reason": reason},
        )

    async def _async_resume(self) -> PatchRun:
        """Pick up the order of a previous setup or of the time before a restart."""
        runs = self.hass.data.setdefault(_RUNNING, {})
        if (run := runs.get(self.entry.entry_id)) is None:
            run = PatchRun(self.hass, self.entry.entry_id)
            await run.async_load()
            runs[self.entry.entry_id] = run
            if run.state == "running" and run.order["key"] in {
                RESTART_KEY,
                f"{ACTION_PREFIX}restart",
            }:
                await run.async_finish("succeeded", None)
            elif run.state == "running" and run.is_action:
                await run.async_finish("failed", "interrupted")
            elif run.state == "running":
                run.run(
                    run.async_verify(VERIFY_SECONDS, "interrupted"),
                    "HA Monitor update check",
                )
        return run

    async def _async_run(self) -> None:
        try:
            self._run = await self._async_resume()
        except Exception:
            # Without this memory an order could run twice.
            _LOGGER.error("Patch management stopped: its storage cannot be read")
            self._block("storage_failed")
            return
        failures = 0
        while True:
            delay = float(PATCH_INTERVAL)
            self._run.changed.clear()
            try:
                again = await self.async_exchange()
            except AuthenticationError:
                # The heartbeat reports this and starts the reauthentication.
                self.status, self.last_error = "blocked", "invalid_auth"
                return
            except AgentError as err:
                failures += 1
                if isinstance(err, ProtocolError):
                    delay = float(BACKOFF_CAP)
                    self._block(str(err))
                else:
                    self.status, self.last_error = "retrying", str(err)
                    backoff = min(BACKOFF_CAP, 60 * 2 ** min(failures - 1, 4))
                    retry_after = (
                        err.retry_after if isinstance(err, TransportError) else None
                    )
                    delay = max(backoff * random.uniform(0.5, 1), retry_after or 0)
                await asyncio.sleep(delay)
                continue
            except Exception:
                _LOGGER.exception("Patch management failed; it will retry")
                self.status, self.last_error = "retrying", "internal_error"
                await asyncio.sleep(BACKOFF_CAP)
                continue
            failures = 0
            self.status, self.last_error = "online", None
            self.last_contact = dt_util.utcnow()
            self._clear_issue()
            await asyncio.sleep(REQUEST_GAP)
            if again:
                continue
            # A finished installation is reported without waiting for the next minute.
            with suppress(TimeoutError):
                async with asyncio.timeout(delay * random.uniform(0.9, 1)):
                    await self._run.changed.wait()

    async def async_exchange(self) -> bool:
        """One request. True asks for another one soon, to report a new state."""
        assert self._run is not None
        run = self._run
        offers = self.offers()
        await self._async_read_notes(offers)
        for offer in offers.values():
            if months := self._months(offer):
                await self._posts.async_read(months)
        report = dict(run.order) if run.order else None
        body = encode_payload(
            {
                "schema_version": SCHEMA_VERSION,
                "instance_id": self.entry.data[CONF_INSTANCE_ID],
                "sent_at": dt_util.utcnow().isoformat(),
                "consent": {
                    "categories": self.categories,
                    "large": self.large,
                    "restart": self.restart,
                    "actions": self.actions,
                },
                "reloadable": [
                    {
                        "key": key,
                        "domain": entry.domain,
                        "name": approved_name(entry.title)
                        if self.entry.options.get(CONF_HEALTH_NAMES, False)
                        else None,
                    }
                    for key, entry in self.reloadable().items()
                ],
                "restart_required": self.restart_required,
                "offers": [self._describe(offer) for offer in offers.values()],
                "report": report
                and {
                    "order_id": report["id"],
                    "state": report["state"],
                    "code": report.get("code"),
                    "installed_version": report.get("installed_version"),
                    "restart_required": report.get("restart_required", False),
                },
            }
        )
        if len(body) > MAX_PATCH_BODY_BYTES:
            raise ProtocolError("payload_too_large")
        reply = await self.heartbeat.client.async_patch(
            body, self.entry.data[CONF_AGENT_TOKEN]
        )
        return await self._async_follow(run, report, reply)

    async def _async_follow(
        self, run: PatchRun, report: dict[str, Any] | None, reply: PatchReply
    ) -> bool:
        if report is not None:
            if report["state"] == "claimed":
                if reply.start != report["id"]:
                    # Cancelled or expired in the meantime. Nothing has happened yet.
                    run.order = None
                    await run.async_save()
                    return False
                await self._async_start(run)
                return True
            if (
                report["state"] in {"succeeded", "failed", "refused"}
                and reply.acknowledged == report["id"]
            ):
                run.order = None
                await run.async_save()
            if run.order is not None:
                return False
        if reply.order is None:
            return False
        run.order = {
            "id": reply.order.id,
            "key": reply.order.key,
            "from_version": reply.order.from_version,
            "to_version": reply.order.to_version,
            "target": reply.order.target,
            "expires_at": reply.order.expires_at.isoformat(),
            "state": "claimed",
        }
        try:
            self._check(run)
        except Refused as err:
            await run.async_finish("refused", str(err))
        else:
            await run.async_save()
        return True

    async def _async_start(self, run: PatchRun) -> None:
        """The monitor has confirmed the order. Check again, remember it, begin."""
        assert run.order is not None
        try:
            offer = self._check(run)
        except Refused as err:
            await run.async_finish("refused", str(err))
            return
        if offer is None:
            entry = self.reloadable().get(run.order.get("target") or "")
            run.begin()
            # Must be on disk first, so that no restart can repeat the order.
            await run.async_save()
            action = run.order["key"].removeprefix(ACTION_PREFIX)
            if action == "backup":
                _LOGGER.info("Creating a backup as ordered by the monitor")
                run.run(run.async_order_backup(), "HA Monitor backup")
                return
            if action == "reload":
                assert entry is not None
                _LOGGER.info("Reloading %s as ordered by the monitor", entry.domain)
                run.run(run.async_reload(entry), "HA Monitor reload")
                return
            _LOGGER.info("Restarting Home Assistant as ordered by the monitor")
            run.run(run.async_restart(), "HA Monitor restart")
            return
        entity = self.hass.data[DATA_COMPONENT].get_entity(run.order["key"])
        run.begin()
        # Must be on disk first: the installation may restart Home Assistant.
        await run.async_save()
        _LOGGER.info(
            "Installing an update ordered by the monitor: %s to %s",
            run.order["key"],
            run.order["to_version"],
        )
        run.run(
            run.async_execute(
                offer.features,
                # Older releases of Home Assistant do not have this property.
                bool(getattr(entity, "restart_required", False)),
            ),
            "HA Monitor update",
        )

    def _check(self, run: PatchRun) -> Offer | None:
        """Every condition that protects this Home Assistant. None stands for anything but an update."""
        order = run.order
        assert order is not None
        if order["id"] in run.done:
            raise Refused("already_processed")
        if (expires := _time(order["expires_at"])) is None or (
            expires <= dt_util.utcnow()
        ):
            raise Refused("expired")
        if run.exhausted():
            raise Refused("daily_limit")
        if run.is_action:
            self._check_action(order)
            return None
        if order["key"] == RESTART_KEY:
            self._check_restart()
            return None
        if (offer := self.offers().get(order["key"])) is None:
            raise Refused("not_offered")
        if (
            offer.record.latest_version != order["to_version"]
            or offer.record.installed_version != order["from_version"]
        ):
            raise Refused("version_changed")
        if offer.step in LARGE and not self.large:
            raise Refused("large_not_allowed")
        if offer.record.in_progress is not False:
            raise Refused("in_progress")
        return offer

    def _check_action(self, order: dict[str, Any]) -> None:
        action = order["key"].removeprefix(ACTION_PREFIX)
        if action not in self.actions:
            raise Refused("action_not_allowed")
        if action == "reload" and order["target"] not in self.reloadable():
            raise Refused("target_missing")
        self._check_idle()

    def _check_restart(self) -> None:
        if not self.restart:
            raise Refused("restart_not_allowed")
        if not self.restart_required:
            raise Refused("restart_not_needed")
        self._check_idle()

    def _check_idle(self) -> None:
        """Nothing may disturb a backup or an update."""
        manager = self.hass.data.get(DATA_MANAGER)
        if (manager is not None and manager.state != "idle") or any(
            state.attributes.get("in_progress")
            for state in self.hass.states.async_all("update")
        ):
            raise Refused("in_progress")

    @callback
    def offers(self) -> dict[str, Offer]:
        """Installable updates in the approved categories, as Home Assistant offers them."""
        categories = self.categories
        result: dict[str, Offer] = {}
        inventory = collect_update_inventory(self.hass, True, [], discover=True)
        for record in inventory.records:
            if (
                record.category not in categories
                or record.availability != "available"
                or not record.supports_install
                or record.latest_version is None
                or not _KEY.fullmatch(record.entity_id)
                or (state := self.hass.states.get(record.entity_id)) is None
            ):
                continue
            if len(result) == MAX_OFFERS:
                break
            url = state.attributes.get("release_url")
            result[record.entity_id] = Offer(
                record,
                state.attributes["supported_features"],
                url
                if isinstance(url, str) and re.fullmatch(r"https://[!-~]{1,500}", url)
                else None,
            )
        return result

    def _describe(self, offer: Offer) -> dict[str, Any]:
        record = offer.record
        return {
            "key": record.entity_id,
            "name": record.name or record.entity_id,
            "category": record.category,
            "installed_version": record.installed_version,
            "version": record.latest_version,
            "breaking": self._breaking(offer),
            "affected": self._affected(offer) or [],
            "release_url": offer.release_url,
        }

    def _breaking(self, offer: Offer) -> str:
        """Hints only: "none" means that nothing was found, not that nothing breaks."""
        record = offer.record
        if record.category == "core" and self._repairs_until(record):
            return "repairs"
        if (affected := self._affected(offer)) is not None:
            return "release" if affected else "none"
        return self._notes.get((record.entity_id, record.latest_version), "unknown")

    @staticmethod
    def _months(offer: Offer) -> list[str] | None:
        """Monthly releases of Core on the way to the offered version."""
        record = offer.record
        if record.category != "core":
            return None
        return months_between(record.installed_version, record.latest_version)

    def _affected(self, offer: Offer) -> list[dict[str, Any]] | None:
        months = self._months(offer)
        return None if months is None else self._posts.affected(months)

    def _repairs_until(self, record: UpdateObservation) -> bool:
        """Does this installation use something that stops working on the way?"""
        for issue in ir.async_get(self.hass).issues.values():
            if not issue.active or not issue.breaks_in_ha_version:
                continue
            with suppress(AwesomeVersionException):
                if (
                    AwesomeVersion(record.installed_version)
                    < AwesomeVersion(issue.breaks_in_ha_version)
                    <= AwesomeVersion(record.latest_version)
                ):
                    return True
        return False

    async def _async_read_notes(self, offers: dict[str, Offer]) -> None:
        """Look for the word in the release notes that the component provides."""
        wanted = {(key, offer.record.latest_version) for key, offer in offers.items()}
        self._notes = {
            key: value for key, value in self._notes.items() if key in wanted
        }
        missing = [
            (key, offer)
            for key, offer in offers.items()
            if (key, offer.record.latest_version) not in self._notes
            # The OS only returns a notice about the reboot.
            and offer.record.category not in {"core", "os"}
            and offer.features & UpdateEntityFeature.RELEASE_NOTES
        ]
        for key, offer in missing[:NOTES_PER_ROUND]:
            entity = self.hass.data[DATA_COMPONENT].get_entity(key)
            text = None
            if entity is not None:
                with suppress(Exception):
                    async with asyncio.timeout(NOTES_TIMEOUT):
                        text = await entity.async_release_notes()
            self._notes[key, offer.record.latest_version] = (
                "unknown"
                if not isinstance(text, str) or not text.strip()
                else "notes"
                if _BREAKING.search(text)
                else "none"
            )

    async def async_stop(self) -> None:
        """Stop asking. A running installation continues and is reported later."""
        self._stopped = True
        if self._start_listener is not None:
            self._start_listener()
            self._start_listener = None
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
