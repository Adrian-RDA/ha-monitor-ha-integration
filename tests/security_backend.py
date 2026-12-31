"""Independent Security v1 receiver validation for the simulated TLS backend."""

from ipaddress import ip_address
import re
from uuid import UUID

from homeassistant.util import dt as dt_util

COLLECTIONS = {
    "failed_logins": (1000, {"observing_since"}),
    "ip_bans": (500, set()),
    "tokens": (250, {"usage_tracking"}),
    "users": (250, set()),
}
CHECKS = {
    "ip_ban",
    "trusted_networks",
    "trusted_networks_bypass",
    "trusted_networks_scope",
    "trusted_proxies_scope",
    "external_url_tls",
    "debugger",
}


def _time(value, upper=None):
    parsed = dt_util.parse_datetime(value)
    assert parsed is not None and parsed.tzinfo
    assert upper is None or parsed <= upper
    return parsed


def _key(value):
    assert re.fullmatch(r"[0-9a-f]{64}", value)


def _source(value):
    assert str(ip_address(value)) == value


def validate_security(payload):
    assert set(payload) == {"schema_version", "instance_id", "sent_at", "report"}
    assert payload["schema_version"] == 1
    report = payload["report"]
    assert set(report) == {
        "report_id",
        "observed_at",
        "configuration",
        *COLLECTIONS,
    }
    assert str(UUID(report["report_id"])) == report["report_id"]
    observed = _time(report["observed_at"], _time(payload["sent_at"]))
    for section, (cap, extra) in COLLECTIONS.items():
        value = report[section]
        assert set(value) == {"coverage", "total", "items"} | extra
        assert value["coverage"] in {
            "complete",
            "partial",
            "unavailable",
            "unsupported",
        }
        total, items = value["total"], value["items"]
        assert len(items) <= cap and (total is None or total >= len(items))
        if value["coverage"] == "complete":
            assert total == len(items)
        if value["coverage"] in {"unavailable", "unsupported"}:
            assert total is None and not items
    failures = report["failed_logins"]
    assert (failures["observing_since"] is None) == (
        failures["coverage"] in {"unavailable", "unsupported"}
    )
    for item in failures["items"]:
        assert set(item) == {"minute", "source", "kind", "count"}
        minute = _time(item["minute"], observed)
        assert minute.second == minute.microsecond == 0
        _source(item["source"])
        assert item["kind"] in {"login", "token", "websocket", "api", "other"}
        assert type(item["count"]) is int and item["count"] >= 1
    for item in report["ip_bans"]["items"]:
        assert set(item) == {"address", "banned_at"}
        _source(item["address"])
        if item["banned_at"]:
            _time(item["banned_at"], observed)
    for item in report["tokens"]["items"]:
        assert set(item) == {
            "key",
            "name",
            "user",
            "created_at",
            "expires_at",
            "last_used_at",
            "last_used_ip",
        }
        _key(item["key"])
        _key(item["user"])
        for field in ("created_at", "last_used_at"):
            if item[field]:
                _time(item[field], observed)
        if item["last_used_ip"] is not None:
            assert item["last_used_at"] is not None
            _source(item["last_used_ip"])
    for item in report["users"]["items"]:
        assert set(item) == {
            "key",
            "name",
            "owner",
            "admin",
            "active",
            "local_only",
            "password_login",
            "mfa",
        }
        _key(item["key"])
        for field in ("owner", "admin", "active", "local_only", "password_login"):
            assert type(item[field]) is bool
        assert item["mfa"] is None or type(item["mfa"]) is bool
    configuration = report["configuration"]
    assert set(configuration) == {"coverage", "items"}
    codes = [item["code"] for item in configuration["items"]]
    assert len(codes) == len(set(codes)) and set(codes) <= CHECKS
    for item in configuration["items"]:
        assert set(item) == {"code", "status"}
        assert item["status"] in {"pass", "fail", "unknown"}
