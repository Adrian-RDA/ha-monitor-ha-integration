"""Security v1 against HA's real HTTP, ban and auth code."""

import asyncio
from datetime import timedelta
from ipaddress import ip_network
import json
import logging
from types import SimpleNamespace
from unittest.mock import patch

from homeassistant.auth.models import TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN
from homeassistant.components.http import current_request
from homeassistant.components.http.ban import KEY_BAN_MANAGER
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.ha_monitor_agent.const import DOMAIN, SECURITY_SECTIONS
from custom_components.ha_monitor_agent.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.ha_monitor_agent.security import fit_security_report
from custom_components.ha_monitor_agent.security_collectors import (
    BAN_LOGGER,
    SECURITY_CAPS,
    FailedLoginObserver,
    access_kind,
    collect_configuration,
    collect_tokens,
    neutral_section,
)


async def start(hass, backend, entry, sections=SECURITY_SECTIONS, **options):
    hass.config_entries.async_update_entry(
        entry, options={"security_sections": list(sections), **options}
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_security(hass, backend, entry)
    return entry.runtime_data.security


async def wait_security(hass, backend, entry):
    await asyncio.wait_for(backend.security_started.wait(), 2)
    async with entry.runtime_data.security.uploader._send_lock:
        pass
    await hass.async_block_till_done()
    backend.security_started.clear()


def reject(source, path="/auth/login_flow/x", host="host.example"):
    request = SimpleNamespace(remote=source, path=path) if source else None
    token = current_request.set(request)
    logging.getLogger(BAN_LOGGER).warning(
        "Login attempt or request with invalid authentication from"
        f" {host} ({source}). Requested URL: '{path}'. (agent)"
    )
    current_request.reset(token)


async def test_nothing_is_collected_or_sent_without_an_approved_section(
    hass, backend, entry
):
    handlers = list(logging.getLogger(BAN_LOGGER).handlers)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    security = entry.runtime_data.security
    await security.async_collect()
    assert security.data is None and not backend.security_requests
    assert logging.getLogger(BAN_LOGGER).handlers == handlers


async def test_real_rejected_requests_are_counted_without_url_or_agent(
    hass, backend, entry, hass_client_no_auth
):
    assert await async_setup_component(
        hass, "http", {"http": {"login_attempts_threshold": 3}}
    )
    assert await async_setup_component(hass, "api", {})
    client = await hass_client_no_auth()
    security = await start(hass, backend, entry)
    for _ in range(3):
        response = await client.get(
            "/api/states?secret=query",
            headers={"Authorization": "Bearer leaked", "User-Agent": "leaked-agent"},
        )
        assert response.status == 401
    # Moving HA's clock would also expire its trial period for new HTTP settings.
    security.uploader._next_attempt = None
    await security.async_collect()
    await security.uploader.async_send_once()
    payload = backend.security_requests[-1][0]
    report = payload["report"]
    assert sum(item["count"] for item in report["failed_logins"]["items"]) == 3
    assert {item["kind"] for item in report["failed_logins"]["items"]} == {"api"}
    assert report["failed_logins"]["coverage"] == "complete"
    source = report["failed_logins"]["items"][0]["source"]
    assert [item["address"] for item in report["ip_bans"]["items"]] == [source]
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["security"]["coverage"]["failed_logins"] == "complete"
    for text in (json.dumps(payload), json.dumps(diagnostics, default=str)):
        assert "secret" not in text and "leaked" not in text
        assert "/api/states" not in text and backend.token not in text
    assert source not in json.dumps(diagnostics["security"], default=str)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert security.failed_logins not in logging.getLogger(BAN_LOGGER).handlers


async def test_each_section_needs_its_own_approval(hass, backend, entry):
    security = await start(hass, backend, entry, ["users"])
    report = backend.security_requests[0][0]["report"]
    assert report["users"]["coverage"] == "complete"
    for section in set(SECURITY_SECTIONS) - {"users"}:
        assert report[section] == neutral_section(section, "unsupported")
    assert security.failed_logins not in logging.getLogger(BAN_LOGGER).handlers


async def test_users_and_tokens_are_pseudonymous_unless_names_are_approved(
    hass, backend, entry, hass_admin_user, hass_admin_credential
):
    await hass.auth.async_link_user(hass_admin_user, hass_admin_credential)
    token = await hass.auth.async_create_refresh_token(
        hass_admin_user,
        client_name="Private label",
        token_type=TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN,
        access_token_expiration=timedelta(days=3650),
    )
    access = hass.auth.async_create_access_token(token)
    await start(hass, backend, entry)
    payload = backend.security_requests[0][0]
    user = payload["report"]["users"]["items"][0]
    item = payload["report"]["tokens"]["items"][0]
    assert user["admin"] and user["password_login"] and user["mfa"] is False
    assert user["name"] is item["name"] is None and item["user"] == user["key"]
    # Issuing a token is not use, whatever HA stores for it.
    assert item["last_used_at"] is item["last_used_ip"] is None
    text = json.dumps(payload)
    for secret in (
        access,
        token.token,
        token.jwt_key,
        token.id,
        hass_admin_user.id,
        "Private label",
        hass_admin_user.name,
    ):
        assert secret not in text

    backend.security_requests.clear()
    hass.config_entries.async_update_entry(
        entry,
        options={"security_sections": ["users", "tokens"], "security_names": True},
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await wait_security(hass, backend, entry)
    report = backend.security_requests[0][0]["report"]
    assert report["users"]["items"][0]["name"] == hass_admin_user.name
    assert report["tokens"]["items"][0]["name"] == "Private label"
    assert report["tokens"]["items"][0]["key"] == item["key"]


@pytest.mark.parametrize("native", [False, True])
async def test_last_token_use_requires_native_tracking(
    hass, hass_admin_user, monkeypatch, native
):
    token = await hass.auth.async_create_refresh_token(
        hass_admin_user,
        client_name="Tracked",
        token_type=TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN,
    )
    now = dt_util.utcnow()
    token.last_used_at, token.last_used_ip = now, "::ffff:192.0.2.7"
    # HA 2026.12 added this method together with the use it records.
    method = "async_log_access_token_usage"
    if native:
        monkeypatch.setattr(hass.auth, method, lambda *_: None, raising=False)
    else:
        monkeypatch.delattr(type(hass.auth), method, raising=False)
    result = await collect_tokens(hass, "instance", now)
    assert result["usage_tracking"] is native
    assert result["items"][0]["last_used_ip"] == ("192.0.2.7" if native else None)
    assert result["items"][0]["last_used_at"] == (now.isoformat() if native else None)


async def test_real_token_use_is_reported_when_home_assistant_records_it(
    hass, hass_admin_user, hass_client_no_auth
):
    assert await async_setup_component(hass, "api", {})
    token = await hass.auth.async_create_refresh_token(
        hass_admin_user,
        client_name="Used",
        token_type=TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN,
    )
    access_token = hass.auth.async_create_access_token(token)
    client = await hass_client_no_auth()
    response = await client.get(
        "/api/", headers={"Authorization": f"Bearer {access_token}"}
    )
    assert response.status == 200
    result = await collect_tokens(hass, "instance", dt_util.utcnow())
    item = result["items"][0]
    version = tuple(int(part) for part in HA_VERSION.split(".")[:2])
    assert result["usage_tracking"] is (version >= (2026, 12))
    if result["usage_tracking"]:
        assert item["last_used_at"] and item["last_used_ip"] == "127.0.0.1"
    else:
        assert item["last_used_at"] is item["last_used_ip"] is None


async def test_observer_window_grouping_and_hostile_reverse_dns(freezer):
    observer = FailedLoginObserver()
    observer.start()
    try:
        freezer.move_to("2026-12-31 10:00:10+00:00")
        reject("192.0.2.1")
        reject("192.0.2.1")
        reject("fe80::1%eth0", "/api/websocket")
        result = observer.collect(dt_util.utcnow())
        assert result["coverage"] == "complete"
        assert [(i["source"], i["kind"], i["count"]) for i in result["items"]] == [
            ("fe80::1", "websocket", 1),
            ("192.0.2.1", "login", 2),
        ]
        # A reverse DNS name must never replace the address HA saw.
        reject("192.0.2.9", host="x (198.51.100.1). Requested URL: '/'")
        result = observer.collect(dt_util.utcnow())
        assert "192.0.2.9" in {item["source"] for item in result["items"]}
        assert "198.51.100.1" not in json.dumps(result)
        reject(None)
        result = observer.collect(dt_util.utcnow())
        assert result["coverage"] == "partial" and result["total"] is None
        freezer.tick(timedelta(hours=24))
        result = observer.collect(dt_util.utcnow())
        assert result["coverage"] == "complete" and result["items"] == []
        freezer.tick(60)
        for index in range(SECURITY_CAPS["failed_logins"] + 5):
            reject(f"2001:db8::{index + 1:x}")
        result = observer.collect(dt_util.utcnow())
        assert len(result["items"]) == SECURITY_CAPS["failed_logins"]
        assert result["coverage"] == "partial"
    finally:
        observer.stop()


async def test_hidden_log_messages_never_look_like_zero_attempts():
    logger = logging.getLogger(BAN_LOGGER)
    observer = FailedLoginObserver()
    observer.start()
    level = logger.level

    def hide(_record):
        return False

    try:
        logger.setLevel(logging.ERROR)
        assert observer.collect(dt_util.utcnow())["coverage"] == "unavailable"
        logger.setLevel(level)
        logger.addFilter(hide)
        assert observer.collect(dt_util.utcnow())["coverage"] == "partial"
    finally:
        logger.removeFilter(hide)
        logger.setLevel(level)
        observer.stop()


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        ("/auth/login_flow", "login"),
        ("/auth/token", "token"),
        ("/api/websocket", "websocket"),
        ("/api/states", "api"),
        ("/local/x", "other"),
    ],
)
def test_access_kind(path, kind):
    assert access_kind(path) == kind


async def test_configuration_checks_report_codes_without_values(hass):
    assert await async_setup_component(hass, "http", {"http": {}})
    result = {i["code"]: i["status"] for i in collect_configuration(hass)["items"]}
    assert result == {
        "ip_ban": "fail",
        "trusted_networks": "pass",
        "trusted_networks_bypass": "pass",
        "trusted_networks_scope": "pass",
        "trusted_proxies_scope": "pass",
        "external_url_tls": "unknown",
        "debugger": "pass",
    }

    class Provider:
        config = {"allow_bypass_login": True}
        trusted_networks = [ip_network("192.168.0.0/16"), ip_network("8.8.8.0/24")]

    hass.config.external_url = "http://private.example:8123"
    hass.http.trusted_proxies = [ip_network("0.0.0.0/0")]
    hass.config.components.add("debugpy")
    with patch.object(hass.auth, "get_auth_providers", return_value=[Provider()]):
        collected = collect_configuration(hass)
    assert {item["status"] for item in collected["items"]} == {"fail"}
    assert "private.example" not in json.dumps(collected)

    with patch.object(hass.auth, "get_auth_providers", side_effect=RuntimeError):
        collected = collect_configuration(hass)
    assert collected["coverage"] == "partial"


async def test_failed_section_is_unavailable_and_keeps_the_others(hass, backend, entry):
    with patch(
        "custom_components.ha_monitor_agent.security.collect_tokens",
        side_effect=RuntimeError(backend.token),
    ):
        await start(hass, backend, entry)
    report = backend.security_requests[0][0]["report"]
    assert report["tokens"] == neutral_section("tokens", "unavailable")
    assert report["users"]["coverage"] == "complete"


async def test_ip_ban_list_is_unavailable_when_banning_is_off(hass, backend, entry):
    assert await async_setup_component(
        hass, "http", {"http": {"ip_ban_enabled": False}}
    )
    assert KEY_BAN_MANAGER not in hass.http.app
    await start(hass, backend, entry)
    report = backend.security_requests[0][0]["report"]
    assert report["ip_bans"]["coverage"] == "unavailable"


async def test_reports_repeat_every_five_minutes(hass, backend, entry, freezer):
    await start(hass, backend, entry, ["users"])
    freezer.tick(301)
    async_fire_time_changed(hass)
    await wait_security(hass, backend, entry)
    first, second = (item[0]["report"] for item in backend.security_requests)
    assert first["report_id"] != second["report_id"]


async def test_older_server_stops_only_security(hass, backend, entry):
    backend.security_responses.append(404)
    security = await start(hass, backend, entry)
    assert security.uploader.status == "blocked"
    assert ir.async_get(hass).async_get_issue(
        DOMAIN, f"security_blocked_{entry.entry_id}"
    )
    assert entry.runtime_data.status == "online"


def test_oversized_report_is_trimmed_visibly():
    report = {
        section: neutral_section(section, "unsupported")
        for section in SECURITY_SECTIONS
    }
    report["tokens"] = {
        "coverage": "complete",
        "total": 250,
        "usage_tracking": True,
        "items": [{"name": "ü" * 120, "key": str(i)} for i in range(250)],
    }
    fitted = fit_security_report(report, "x" * 36, 50_000)
    assert len(json.dumps(fitted, separators=(",", ":"))) <= 50_000
    assert 0 < len(fitted["tokens"]["items"]) < 250
    assert fitted["tokens"]["coverage"] == "partial"
    assert fitted["tokens"]["total"] == 250
    assert len(report["tokens"]["items"]) == 250
