"""Patch management against real update entities and a strict monitor stand-in."""

import asyncio
from datetime import timedelta
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from homeassistant.components.backup.const import DATA_MANAGER
from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.components.update.const import DATA_COMPONENT
from homeassistant.config_entries import ConfigEntryState, ConfigFlow
from homeassistant.exceptions import ConfigEntryError, HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    MockModule,
    mock_config_flow,
    mock_integration,
    mock_platform,
)

from custom_components.ha_monitor_agent import patches
from custom_components.ha_monitor_agent.client import RESTART_KEY
from custom_components.ha_monitor_agent.const import DOMAIN
from custom_components.ha_monitor_agent.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.ha_monitor_agent.release_posts import ReleasePosts
from custom_components.ha_monitor_agent.versions import version_step

from . import LEGACY_HARNESS

KEY = "update.example"
BACKUP = UpdateEntityFeature.INSTALL | UpdateEntityFeature.BACKUP


class Component(UpdateEntity):
    """A component whose installation the test controls."""

    _attr_should_poll = False

    def __init__(self, installed="1.0.0", latest="1.0.1", features=BACKUP, **attrs):
        self.entity_id = attrs.pop("entity_id", KEY)
        self._attr_installed_version = installed
        self._attr_latest_version = latest
        self._attr_supported_features = features
        self.calls = []
        self.error = None
        self.gate = None
        self.changes = True
        self.notes = None
        for name, value in attrs.items():
            setattr(self, f"_attr_{name}", value)

    async def async_install(self, version, backup, **kwargs):
        self.calls.append((version, backup))
        if self.gate is not None:
            await self.gate.wait()
        if self.error:
            raise self.error
        if self.changes:
            self._attr_installed_version = self._attr_latest_version
            self.async_write_ha_state()

    async def async_release_notes(self):
        return self.notes


class NeedsRestart(Component):
    """Only newer releases of Home Assistant know this property themselves."""

    restart_required = True


class Monitor:
    """Hands out one order the way the server does."""

    def __init__(self, backend):
        self.backend = backend
        backend.patch_handler = self.answer
        self.order = None
        self.confirm = True
        self.result = None
        self.finished = asyncio.Event()

    def place(self, **changes):
        self.order = {
            "id": str(uuid4()),
            "key": KEY,
            "from_version": "1.0.0",
            "to_version": "1.0.1",
            "expires_at": (dt_util.utcnow() + timedelta(hours=1)).isoformat(),
            **changes,
        }
        self.finished.clear()
        return self.order

    def answer(self, payload):
        report = payload["report"]
        if report is None:
            return {"order": self.order}
        if report["state"] == "claimed":
            return {"start": report["order_id"] if self.confirm else None}
        if report["state"] == "running":
            return {}
        self.result, self.order = report, None
        self.finished.set()
        return {"acknowledged": report["order_id"]}

    async def wait(self):
        await asyncio.wait_for(self.finished.wait(), 5)
        return self.result["state"], self.result["code"]


@pytest.fixture
def monitor(backend):
    return Monitor(backend)


@pytest.fixture(autouse=True)
def quick():
    with (
        patch.object(patches, "PATCH_INTERVAL", 0.05),
        patch.object(patches, "REQUEST_GAP", 0.01),
        patch.object(patches, "VERIFY_SECONDS", 0.1),
        patch.object(patches, "VERIFY_POLL_SECONDS", 0.01),
        patch.object(ReleasePosts, "_async_text", return_value=None),
    ):
        yield


async def start(hass, entry, *components, **options):
    if components:
        assert await async_setup_component(hass, "update", {})
        await hass.data[DATA_COMPONENT].async_add_entities(components)
    hass.config_entries.async_update_entry(
        entry, options={"patch_categories": ["other"], **options}
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    return entry.runtime_data.patches


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():  # noqa: ASYNC110
            await asyncio.sleep(0.01)


@pytest.mark.parametrize(
    ("category", "old", "new", "step"),
    json.loads(Path(__file__).with_name("version_steps.json").read_text()),
)
def test_version_steps(category, old, new, step):
    assert version_step(category, old, new) == step


async def test_nothing_happens_without_consent(hass, backend, entry, monitor):
    component = Component()
    monitor.place()
    patches_ = await start(hass, entry, component, patch_categories=[])
    await asyncio.sleep(0.1)
    assert patches_.status == "disabled"
    assert not backend.patch_requests and not component.calls


async def test_installs_with_backup_and_reports(hass, backend, entry, monitor):
    component = Component(
        release_url="https://example.org/notes", entity_description=None
    )
    order = monitor.place()
    await start(hass, entry, component)
    assert await monitor.wait() == ("succeeded", None)
    assert component.calls == [(None, True)]
    assert monitor.result["installed_version"] == "1.0.1"
    offer = backend.patch_requests[0]["offers"][0]
    assert offer["release_url"] == "https://example.org/notes"
    assert offer["breaking"] == "unknown"
    states = [r["report"]["state"] for r in backend.patch_requests if r["report"]]
    assert states[0] == "claimed" and states[-1] == "succeeded"
    # The same order again, e.g. after the monitor was restored from a backup.
    component._attr_installed_version = "1.0.0"
    component.async_write_ha_state()
    monitor.place(id=order["id"])
    assert await monitor.wait() == ("refused", "already_processed")
    assert len(component.calls) == 1
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["patches"]["status"] == "online"


async def test_specific_version_guards_against_a_newer_offer(hass, entry, monitor):
    component = Component(features=BACKUP | UpdateEntityFeature.SPECIFIC_VERSION)
    monitor.place()
    await start(hass, entry, component)
    assert await monitor.wait() == ("succeeded", None)
    assert component.calls == [("1.0.1", True)]


@pytest.mark.parametrize(
    ("component", "order", "options", "code"),
    [
        ({}, {"to_version": "1.0.2"}, {}, "version_changed"),
        ({}, {"from_version": "0.9.0"}, {}, "version_changed"),
        ({}, {"key": "update.missing"}, {}, "not_offered"),
        ({}, {}, {"patch_categories": ["hacs"]}, "not_offered"),
        ({"features": UpdateEntityFeature(0)}, {}, {}, "not_offered"),
        ({"installed": "1.0.1"}, {}, {}, "not_offered"),
        ({"latest": "2.0.0"}, {"to_version": "2.0.0"}, {}, "large_not_allowed"),
        ({"latest": "nightly"}, {"to_version": "nightly"}, {}, "large_not_allowed"),
        ({}, {"expires_at": "2020-01-01T00:00:00+00:00"}, {}, "expired"),
        (
            {"features": BACKUP | UpdateEntityFeature.PROGRESS, "in_progress": True},
            {},
            {},
            "in_progress",
        ),
    ],
)
async def test_refuses_what_home_assistant_did_not_approve(
    hass, entry, monitor, component, order, options, code
):
    component = Component(**component)
    monitor.place(**order)
    await start(hass, entry, component, **options)
    assert await monitor.wait() == ("refused", code)
    assert not component.calls


async def test_large_step_with_additional_consent(hass, entry, monitor):
    component = Component(latest="2.0.0")
    monitor.place(to_version="2.0.0")
    await start(hass, entry, component, patch_large=True)
    assert await monitor.wait() == ("succeeded", None)


async def test_cancelled_before_the_start(hass, backend, entry, monitor):
    component = Component()
    monitor.confirm = False
    monitor.place()
    await start(hass, entry, component)
    await until(
        lambda: any(
            r["report"] and r["report"]["state"] == "claimed"
            for r in backend.patch_requests
        )
    )
    monitor.order = None
    await until(lambda: backend.patch_requests[-1]["report"] is None)
    assert not component.calls


async def test_daily_limit(hass, entry, monitor):
    component = Component()
    with patch.object(patches, "MAX_PER_DAY", 1):
        monitor.place()
        await start(hass, entry, component)
        assert await monitor.wait() == ("succeeded", None)
        component._attr_latest_version = "1.0.2"
        component.async_write_ha_state()
        monitor.place(from_version="1.0.1", to_version="1.0.2")
        assert await monitor.wait() == ("refused", "daily_limit")
    assert len(component.calls) == 1


@pytest.mark.parametrize(
    ("error", "changes", "code"),
    [
        (RuntimeError("secret"), True, "install_failed"),
        (None, False, "version_unchanged"),
    ],
)
async def test_failed_installation(hass, entry, monitor, caplog, error, changes, code):
    component = Component()
    component.error, component.changes = error, changes
    monitor.place()
    await start(hass, entry, component)
    assert await monitor.wait() == ("failed", code)
    assert monitor.result["installed_version"] == "1.0.0"
    assert len(component.calls) == 1


class Backups:
    """The parts of the backup manager that are read."""

    def __init__(self, hass, agents=("local",), service="create_automatic"):
        self.data = SimpleNamespace(
            create_backup=SimpleNamespace(agent_ids=list(agents)),
            last_completed_automatic_backup=None,
        )
        self.config = SimpleNamespace(data=self.data)
        self.calls = 0
        self.state = "idle"
        self.error = None
        self.completes = True
        hass.data[DATA_MANAGER] = self
        if service:
            hass.services.async_register("backup", service, self.create)

    async def create(self, _call):
        self.calls += 1
        if self.error:
            raise self.error
        if self.completes:
            self.data.last_completed_automatic_backup = dt_util.now()


async def test_own_backup_is_shared_by_following_updates(hass, entry, monitor):
    component = Component(features=UpdateEntityFeature.INSTALL)
    backups = Backups(hass)
    monitor.place()
    await start(hass, entry, component)
    assert await monitor.wait() == ("succeeded", None)
    component._attr_latest_version = "1.0.2"
    component.async_write_ha_state()
    monitor.place(from_version="1.0.1", to_version="1.0.2")
    assert await monitor.wait() == ("succeeded", None)
    assert component.calls == [(None, False)] * 2
    assert backups.calls == 1


@pytest.mark.parametrize(
    ("setup", "code"),
    [
        ({"error": RuntimeError("disk")}, "backup_failed"),
        ({"completes": False}, "backup_failed"),
        ({"agents": (), "service": None}, "backup_not_configured"),
    ],
)
async def test_no_installation_without_backup(hass, entry, monitor, setup, code):
    component = Component(features=UpdateEntityFeature.INSTALL)
    backups = Backups(
        hass, **{k: v for k, v in setup.items() if k in {"agents", "service"}}
    )
    backups.error = setup.get("error")
    backups.completes = setup.get("completes", True)
    monitor.place()
    await start(hass, entry, component)
    assert await monitor.wait() == ("failed", code)
    assert not component.calls


async def test_reload_does_not_interrupt_the_installation(hass, entry, monitor):
    component = Component()
    component.gate = asyncio.Event()
    monitor.place()
    await start(hass, entry, component)
    await until(lambda: component.calls)
    assert await hass.config_entries.async_reload(entry.entry_id)
    component.gate.set()
    assert await monitor.wait() == ("succeeded", None)
    assert len(component.calls) == 1


@pytest.mark.parametrize(
    ("installed", "result"),
    [("1.0.1", ("succeeded", None)), ("1.0.0", ("failed", "interrupted"))],
)
async def test_result_after_a_restart(
    hass, hass_storage, entry, monitor, installed, result
):
    """Core updates end with a restart: only the stored record knows about them."""
    order = monitor.place()
    hass_storage[f"{DOMAIN}.{entry.entry_id}.patches"] = {
        "version": 1,
        "minor_version": 1,
        "key": f"{DOMAIN}.{entry.entry_id}.patches",
        "data": {
            "order": {**order, "state": "running"},
            "started": [dt_util.utcnow().isoformat()],
            "done": [],
            "backup_at": None,
        },
    }
    component = Component(installed=installed)
    await start(hass, entry, component)
    assert await monitor.wait() == result
    assert not component.calls


async def test_unreadable_memory_stops_everything(hass, backend, entry, monitor):
    monitor.place()
    with patch.object(
        patches.PatchRun, "async_load", side_effect=ValueError("corrupt")
    ):
        await start(hass, entry, Component())
        await until(lambda: entry.runtime_data.patches.status == "blocked")
    assert not backend.patch_requests
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"patch_blocked_{entry.entry_id}")


async def test_older_server(hass, backend, entry):
    await start(hass, entry, Component())
    await until(lambda: entry.runtime_data.patches.last_error == "http_404")
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"patch_blocked_{entry.entry_id}"
    )
    assert issue.translation_placeholders == {"reason": "http_404"}
    assert len(backend.patch_requests) == 1


@pytest.mark.parametrize(
    "order",
    [
        {"key": "light.kitchen"},
        {"key": "update.x; rm"},
        {"to_version": 5},
        {"expires_at": "tomorrow"},
        {"id": "1"},
    ],
)
async def test_malformed_orders(hass, entry, monitor, order):
    component = Component()
    monitor.place(**order)
    await start(hass, entry, component)
    await until(lambda: entry.runtime_data.patches.last_error == "invalid_response")
    assert not component.calls


@pytest.mark.parametrize(
    ("notes", "hint"),
    [
        ("## 1.0.1\n\n### Breaking changes\n- x", "notes"),
        ("This is a backwards-incompatible release", "notes"),
        ("Fully backwards compatible", "none"),
        ("Groundbreaking fixes", "none"),
        (None, "unknown"),
    ],
)
async def test_release_notes(hass, backend, entry, monitor, notes, hint):
    component = Component(features=BACKUP | UpdateEntityFeature.RELEASE_NOTES)
    component.notes = notes
    await start(hass, entry, component)
    await until(lambda: backend.patch_requests)
    assert backend.patch_requests[0]["offers"][0]["breaking"] == hint


@pytest.mark.parametrize(
    ("breaks", "hint"),
    [("2027.1.0", "repairs"), ("2027.6.0", "unknown"), ("2026.10.0", "unknown")],
)
async def test_core_repairs_announce_breaking_changes(
    hass, backend, entry, monitor, entity_registry, breaks, hint
):
    registered = entity_registry.async_get_or_create(
        "update", "hassio", "home_assistant_core_version_latest"
    )
    ir.async_create_issue(
        hass,
        "template",
        "deprecated",
        breaks_in_ha_version=breaks,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="x",
    )
    hass.states.async_set(
        registered.entity_id,
        "on",
        {
            "installed_version": "2026.12.4",
            "latest_version": "2027.1.0",
            "supported_features": 11,
            "in_progress": False,
        },
    )
    await start(hass, entry, patch_categories=["core"])
    await until(lambda: backend.patch_requests)
    assert backend.patch_requests[0]["offers"][0]["breaking"] == hint


async def test_removing_the_entry_deletes_the_memory(
    hass, hass_storage, entry, monitor
):
    monitor.place()
    await start(hass, entry, Component())
    await monitor.wait()
    key = f"{DOMAIN}.{entry.entry_id}.patches"
    assert key in hass_storage
    await hass.config_entries.async_remove(entry.entry_id)
    assert key not in hass_storage


@pytest.mark.parametrize("used", [True, False])
async def test_release_post_counts_for_used_integrations(
    hass, backend, entry, monitor, entity_registry, used
):
    registered = entity_registry.async_get_or_create(
        "update", "hassio", "home_assistant_core_version_latest"
    )
    hass.states.async_set(
        registered.entity_id,
        "on",
        {
            "installed_version": "2026.12.4",
            "latest_version": "2027.1.0",
            "supported_features": 11,
            "in_progress": False,
        },
    )
    if used:
        hass.config.components.add("mqtt")
    changelog = "[Release notes](/blog/2027/01/06/release-20271/)"
    post = """
## Backward-incompatible changes

{% details "MQTT" %}
[MQTT documentation]: /integrations/mqtt/
{% enddetails %}
"""
    with patch.object(ReleasePosts, "_async_text", side_effect=[changelog, post]):
        await start(hass, entry, patch_categories=["core"])
        await until(lambda: backend.patch_requests)
    offer = backend.patch_requests[0]["offers"][0]
    assert offer["breaking"] == ("release" if used else "none")
    assert offer["affected"] == (
        [{"version": "2027.1", "title": "MQTT", "general": False}] if used else []
    )


def restart_order(monitor):
    return monitor.place(key=RESTART_KEY, from_version=None, to_version="restart")


def need_restart(hass, domain="hacs"):
    ir.async_create_issue(
        hass,
        domain,
        "restart_required_1_v2",
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="restart_required",
    )


async def test_restart_after_an_update_that_needs_it(hass, backend, entry, monitor):
    calls = []

    async def restart(call):
        calls.append(call)

    component = NeedsRestart()
    monitor.place()
    await start(hass, entry, component, patch_restart=True)
    hass.services.async_register("homeassistant", "restart", restart)
    # Without the own flag of a release that does not know this property yet.
    with patch.object(patches, "system_state", None):
        assert backend.patch_requests[0]["restart_required"] is False
        assert await monitor.wait() == ("succeeded", None)
        await until(lambda: backend.patch_requests[-1]["restart_required"])
        restart_order(monitor)
        await until(lambda: calls)
        # It did not end, so this is a failure and not repeated.
        assert await monitor.wait() == ("failed", "restart_failed")
    assert len(calls) == 1


async def test_restart_is_reported_by_the_next_start(
    hass, hass_storage, entry, monitor
):
    order = restart_order(monitor)
    hass_storage[f"{DOMAIN}.{entry.entry_id}.patches"] = {
        "version": 1,
        "minor_version": 1,
        "key": f"{DOMAIN}.{entry.entry_id}.patches",
        "data": {
            "order": {**order, "state": "running"},
            "started": [dt_util.utcnow().isoformat()],
            "done": [],
            "backup_at": None,
        },
    }
    await start(hass, entry, Component(), patch_restart=True)
    assert await monitor.wait() == ("succeeded", None)


@pytest.mark.parametrize(
    ("options", "needed", "busy", "code"),
    [
        ({}, True, False, "restart_not_allowed"),
        ({"patch_restart": True}, False, False, "restart_not_needed"),
        ({"patch_restart": True}, True, True, "in_progress"),
    ],
)
async def test_restart_is_refused(hass, entry, monitor, options, needed, busy, code):
    calls = []
    hass.services.async_register("homeassistant", "restart", calls.append)
    if needed:
        need_restart(hass)
    backups = Backups(hass)
    backups.state = "create_backup" if busy else "idle"
    restart_order(monitor)
    await start(hass, entry, Component(), **options)
    assert await monitor.wait() == ("refused", code)
    assert not calls


async def test_broken_configuration_prevents_the_restart(hass, entry, monitor):
    async def restart(_call):
        raise HomeAssistantError("secret path")

    hass.services.async_register("homeassistant", "restart", restart)
    need_restart(hass, "marketplace")
    restart_order(monitor)
    await start(hass, entry, Component(), patch_restart=True)
    assert await monitor.wait() == ("failed", "restart_failed")


def action(monitor, kind, target=None, **changes):
    return monitor.place(
        key=f"action.{kind}",
        from_version=None,
        to_version=kind,
        target=target,
        **changes,
    )


async def begin(hass, entry, *actions, **options):
    """Actions work without any consent for updates."""
    return await start(
        hass, entry, patch_categories=[], actions=list(actions), **options
    )


async def test_ordered_backup_is_always_a_new_one(hass, backend, entry, monitor):
    backups = Backups(hass)
    backups.data.last_completed_automatic_backup = dt_util.now()
    action(monitor, "backup")
    await begin(hass, entry, "backup")
    assert await monitor.wait() == ("succeeded", None)
    assert backups.calls == 1
    request = backend.patch_requests[0]
    assert request["consent"]["actions"] == ["backup"]
    assert request["offers"] == request["reloadable"] == []
    backups.error = RuntimeError("disk")
    action(monitor, "backup")
    assert await monitor.wait() == ("failed", "backup_failed")


async def test_ordered_restart_needs_no_waiting_update(hass, entry, monitor):
    calls = []

    async def restart(call):
        calls.append(call)

    hass.services.async_register("homeassistant", "restart", restart)
    action(monitor, "restart")
    await begin(hass, entry, "restart")
    assert await monitor.wait() == ("failed", "restart_failed")
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("kind", "result"),
    [("restart", ("succeeded", None)), ("backup", ("failed", "interrupted"))],
)
async def test_action_after_a_restart(hass, hass_storage, entry, monitor, kind, result):
    order = action(monitor, kind)
    hass_storage[f"{DOMAIN}.{entry.entry_id}.patches"] = {
        "version": 1,
        "minor_version": 1,
        "key": f"{DOMAIN}.{entry.entry_id}.patches",
        "data": {
            "order": {**order, "state": "running"},
            "started": [],
            "done": [],
            "backup_at": None,
        },
    }
    await begin(hass, entry, kind)
    assert await monitor.wait() == result


@pytest.mark.parametrize(
    ("actions", "kind", "busy", "code"),
    [
        (["backup"], "restart", False, "action_not_allowed"),
        (["reload"], "backup", False, "action_not_allowed"),
        (["restart"], "restart", True, "in_progress"),
        (["backup"], "backup", True, "in_progress"),
        (["reload"], "reload", False, "target_missing"),
    ],
)
async def test_action_is_refused(hass, entry, monitor, actions, kind, busy, code):
    calls = []
    hass.services.async_register("homeassistant", "restart", calls.append)
    backups = Backups(hass)
    backups.state = "create_backup" if busy else "idle"
    # Its own entry is never a target.
    action(monitor, kind, entry.entry_id if kind == "reload" else None)
    await begin(hass, entry, *actions)
    assert await monitor.wait() == ("refused", code)
    assert not calls and not backups.calls


async def test_actions_have_a_daily_limit_of_their_own(hass, entry, monitor):
    Backups(hass)
    with patch.object(patches, "MAX_ACTIONS_PER_DAY", 1):
        action(monitor, "backup")
        await begin(hass, entry, "backup")
        assert await monitor.wait() == ("succeeded", None)
        action(monitor, "backup")
        assert await monitor.wait() == ("refused", "daily_limit")


@pytest.fixture
async def hue(hass):
    """Another integration whose setup the test controls."""
    other = MockConfigEntry(domain="hue", title="Flur", entry_id="other")
    other.setups, other.works, other.hang = 0, True, None

    async def setup(_hass, _entry):
        other.setups += 1
        if other.setups > 1 and other.hang:
            await other.hang.wait()
        if not other.works:
            raise ConfigEntryError
        # Releases differ in the result they expect.
        return True if LEGACY_HARNESS else None

    async def unload(_hass, _entry):
        return True if LEGACY_HARNESS else None

    mock_integration(
        hass,
        MockModule("hue", async_setup_entry=setup, async_unload_entry=unload),
    )
    mock_platform(hass, "hue.config_flow", None)
    other.add_to_hass(hass)
    with mock_config_flow("hue", type("Flow", (ConfigFlow,), {})):
        assert await hass.config_entries.async_setup("other")
        yield other


@pytest.mark.parametrize("names", [True, False])
async def test_reloads_one_integration(hass, backend, entry, monitor, hue, names):
    action(monitor, "reload", "other")
    await begin(hass, entry, "reload", health_names=names)
    assert await monitor.wait() == ("succeeded", None)
    assert hue.setups == 2
    assert backend.patch_requests[0]["reloadable"] == [
        {"key": "other", "domain": "hue", "name": "Flur" if names else None}
    ]
    hue.works = False
    action(monitor, "reload", "other")
    assert await monitor.wait() == ("failed", "reload_failed")
    assert hue.state is ConfigEntryState.SETUP_ERROR
    # A broken integration is what this is made for.
    hue.works = True
    action(monitor, "reload", "other")
    assert await monitor.wait() == ("succeeded", None)


async def test_hanging_reload_does_not_block_other_orders(hass, entry, monitor, hue):
    hue.hang = asyncio.Event()
    action(monitor, "reload", "other")
    with patch.object(patches, "RELOAD_SECONDS", 0.05):
        await begin(hass, entry, "reload")
        assert await monitor.wait() == ("failed", "reload_timeout")
    hue.hang.set()
    await until(lambda: hue.state is ConfigEntryState.LOADED)
