"""Read-only Security v1 collectors. No tokens, URLs, headers or raw log text."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
import hashlib
from ipaddress import IPv4Network, IPv6Address, IPv6Network, ip_address
import logging
from typing import Any
from urllib.parse import urlsplit

from homeassistant.auth.models import TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN
from homeassistant.components.http import current_request
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .health_collectors import approved_name

BAN_LOGGER = "homeassistant.components.http.ban"
SECURITY_CAPS = {"failed_logins": 1000, "ip_bans": 500, "tokens": 250, "users": 250}
FAILURE_WINDOW = timedelta(hours=23)
CONFIGURATION_CHECKS = (
    "ip_ban",
    "trusted_networks",
    "trusted_networks_bypass",
    "trusted_networks_scope",
    "trusted_proxies_scope",
    "external_url_tls",
    "debugger",
)

# HA fires no event for rejected logins; this warning is the only public trace. Its
# text carries attacker-controlled parts (reverse DNS, URL, user agent), so it only
# identifies the occasion. Address and path come from the request being handled.
_FAILURE_PREFIX = "Login attempt or request with invalid authentication"


def neutral_section(section: str, coverage: str) -> dict[str, Any]:
    """An explicit statement without findings; never an implied all-clear."""
    if section == "configuration":
        return {"coverage": coverage, "items": []}
    result: dict[str, Any] = {"coverage": coverage, "total": None, "items": []}
    if section == "failed_logins":
        result["observing_since"] = None
    if section == "tokens":
        result["usage_tracking"] = False
    return result


def subject_key(kind: str, value: str, instance_id: str) -> str:
    """Stable per installation, but not the local user or token identifier."""
    return hashlib.sha256(f"{instance_id}\0{kind}\0{value}".encode()).hexdigest()


def address(value: str) -> str:
    """Canonical address without interface scope; raises for anything else."""
    parsed = ip_address(value.split("%", 1)[0])
    if isinstance(parsed, IPv6Address) and parsed.ipv4_mapped is not None:
        parsed = parsed.ipv4_mapped
    return str(parsed)


def _address_or_none(value: str | None) -> str | None:
    try:
        return address(value) if value else None
    except ValueError:
        return None


def _past(value: datetime | None, observed_at: datetime) -> str | None:
    """A UTC timestamp, or null instead of an impossible future time."""
    if value is None:
        return None
    value = dt_util.as_utc(value)
    return value.isoformat() if value <= observed_at else None


def access_kind(path: str) -> str:
    """Reduce the requested path to a fixed category; the path itself is dropped."""
    if path.startswith("/auth/login_flow"):
        return "login"
    if path.startswith("/auth/"):
        return "token"
    if path == "/api/websocket":
        return "websocket"
    if path.startswith("/api/"):
        return "api"
    return "other"


class FailedLoginObserver(logging.Handler):
    """Count rejected authentications per minute, source and category in memory.

    Reports always carry the whole window, so a lost upload loses no attempts.
    """

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self._counts: dict[tuple[datetime, str, str], int] = {}
        self._incomplete_at: datetime | None = None
        self.observing_since: datetime | None = None

    def start(self) -> None:
        if self.observing_since is None:
            self.observing_since = dt_util.utcnow()
            logging.getLogger(BAN_LOGGER).addHandler(self)

    def stop(self) -> None:
        logging.getLogger(BAN_LOGGER).removeHandler(self)
        self.observing_since = None
        self._counts.clear()

    def emit(self, record: logging.LogRecord) -> None:
        # Must never raise into, or log from, HA's authentication path.
        try:
            if not record.getMessage().startswith(_FAILURE_PREFIX):
                return
            now = dt_util.utcnow()
            request = current_request.get()
            if request is None or request.remote is None:
                self._incomplete_at = now
                return
            key = (
                now.replace(second=0, microsecond=0),
                address(request.remote),
                access_kind(request.path),
            )
            self._counts[key] = self._counts.get(key, 0) + 1
            if len(self._counts) > SECURITY_CAPS["failed_logins"]:
                del self._counts[min(self._counts)]
                self._incomplete_at = now
        except Exception:
            self._incomplete_at = dt_util.utcnow()

    def collect(self, observed_at: datetime) -> dict[str, Any]:
        logger = logging.getLogger(BAN_LOGGER)
        if self.observing_since is None or not logger.isEnabledFor(logging.WARNING):
            return neutral_section("failed_logins", "unavailable")
        oldest = observed_at - FAILURE_WINDOW
        self._counts = {
            key: count
            for key, count in self._counts.items()
            if oldest <= key[0] <= observed_at
        }
        # A user-defined log filter may hide attempts before this handler sees them.
        incomplete = bool(logger.filters) or (
            self._incomplete_at is not None and self._incomplete_at >= oldest
        )
        items = [
            {"minute": minute.isoformat(), "source": source, "kind": kind, "count": n}
            for (minute, source, kind), n in sorted(self._counts.items(), reverse=True)
        ]
        return {
            "coverage": "partial" if incomplete else "complete",
            "observing_since": min(self.observing_since, observed_at).isoformat(),
            "total": None if incomplete else len(items),
            "items": items,
        }


def _bounded(
    section: str, items: list[dict[str, Any]], *, incomplete: bool = False
) -> dict[str, Any]:
    cap = SECURITY_CAPS[section]
    return {
        "coverage": "partial" if incomplete or len(items) > cap else "complete",
        "total": None if incomplete else len(items),
        "items": items[:cap],
    }


def collect_ip_bans(hass: HomeAssistant, observed_at: datetime) -> dict[str, Any]:
    """Bans HA is enforcing right now, newest first."""
    from homeassistant.components.http.ban import KEY_BAN_MANAGER

    if (manager := hass.http.app.get(KEY_BAN_MANAGER)) is None:
        return neutral_section("ip_bans", "unavailable")
    items = [
        {
            "address": address(str(ban.ip_address)),
            "banned_at": _past(ban.banned_at, observed_at),
        }
        for ban in manager.ip_bans_lookup.values()
    ]
    items = list({item["address"]: item for item in items}.values())
    items.sort(key=lambda item: (item["banned_at"] or "", item["address"]))
    return _bounded("ip_bans", items[::-1])


async def collect_tokens(
    hass: HomeAssistant,
    instance_id: str,
    observed_at: datetime,
    *,
    include_names: bool = False,
) -> dict[str, Any]:
    """Long-lived token metadata only; neither token, signing key nor local ID."""
    # HA records use of long-lived tokens since 2026.12. Before that,
    # last_used_at only repeats the creation and says nothing about use.
    tracking = hasattr(hass.auth, "async_log_access_token_usage")
    items = []
    for user in await hass.auth.async_get_users():
        for token in user.refresh_tokens.values():
            if token.token_type != TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN:
                continue
            used = token.last_used_at if tracking else None
            # Issuing the token counts as use in HA, without a source address.
            if (
                used is not None
                and token.last_used_ip is None
                and used - token.created_at < timedelta(minutes=1)
            ):
                used = None
            try:
                expires = (token.created_at + token.access_token_expiration).astimezone(
                    UTC
                )
            except OverflowError:
                expires = None
            last_used = _past(used, observed_at)
            items.append(
                {
                    "key": subject_key("token", token.id, instance_id),
                    "name": approved_name(token.client_name) if include_names else None,
                    "user": subject_key("user", user.id, instance_id),
                    "created_at": _past(token.created_at, observed_at),
                    "expires_at": expires.isoformat() if expires else None,
                    "last_used_at": last_used,
                    "last_used_ip": _address_or_none(token.last_used_ip)
                    if last_used
                    else None,
                }
            )
    items.sort(key=lambda item: item["key"])
    return {**_bounded("tokens", items), "usage_tracking": tracking}


async def collect_users(
    hass: HomeAssistant, instance_id: str, *, include_names: bool = False
) -> dict[str, Any]:
    """People who can sign in; HA's own system users are not findings."""
    items = []
    incomplete = False
    for user in await hass.auth.async_get_users():
        if user.system_generated:
            continue
        try:
            mfa: bool | None = bool(await hass.auth.async_get_enabled_mfa(user))
        except Exception:
            mfa, incomplete = None, True
        items.append(
            {
                "key": subject_key("user", user.id, instance_id),
                "name": approved_name(user.name) if include_names else None,
                "owner": user.is_owner,
                "admin": user.is_admin,
                "active": user.is_active,
                "local_only": user.local_only,
                # Trusted networks ask for no password and are checked separately.
                "password_login": any(
                    credential.auth_provider_type != "trusted_networks"
                    for credential in user.credentials
                ),
                "mfa": mfa,
            }
        )
    items.sort(key=lambda item: item["key"])
    return _bounded("users", items, incomplete=incomplete)


def _too_broad(network: IPv4Network | IPv6Network) -> bool:
    return network.prefixlen < (8 if network.version == 4 else 7)


def _fails(value: bool) -> str:
    return "fail" if value else "pass"


def _check_ip_ban(hass: HomeAssistant) -> str:
    from homeassistant.components.http.ban import KEY_BAN_MANAGER, KEY_LOGIN_THRESHOLD

    app = hass.http.app
    return _fails(KEY_BAN_MANAGER not in app or app[KEY_LOGIN_THRESHOLD] < 1)


def _trusted_providers(hass: HomeAssistant) -> Iterable[Any]:
    return hass.auth.get_auth_providers("trusted_networks")


def _check_external_url(hass: HomeAssistant) -> str:
    # An unset address proves neither a protected nor an exposed installation.
    if not hass.config.external_url:
        return "unknown"
    return _fails(urlsplit(hass.config.external_url).scheme != "https")


def collect_configuration(hass: HomeAssistant) -> dict[str, Any]:
    """Fixed check results only: no addresses, networks or configured values."""
    checks = {
        "ip_ban": lambda: _check_ip_ban(hass),
        "trusted_networks": lambda: _fails(any(True for _ in _trusted_providers(hass))),
        "trusted_networks_bypass": lambda: _fails(
            any(
                provider.config.get("allow_bypass_login", False)
                for provider in _trusted_providers(hass)
            )
        ),
        "trusted_networks_scope": lambda: _fails(
            any(
                _too_broad(network) or not network.is_private
                for provider in _trusted_providers(hass)
                for network in provider.trusted_networks
            )
        ),
        "trusted_proxies_scope": lambda: _fails(
            any(_too_broad(network) for network in hass.http.trusted_proxies)
        ),
        "external_url_tls": lambda: _check_external_url(hass),
        "debugger": lambda: _fails("debugpy" in hass.config.components),
    }
    items = []
    incomplete = False
    for code in CONFIGURATION_CHECKS:
        try:
            status = checks[code]()
        except Exception:
            status, incomplete = "unknown", True
        items.append({"code": code, "status": status})
    return {"coverage": "partial" if incomplete else "complete", "items": items}
