"""Independent Connections v1 receiver validation for the simulated TLS backend."""

from datetime import timedelta
from ipaddress import ip_address
import re
from uuid import UUID

from homeassistant.util import dt as dt_util


def _time(value, upper=None):
    parsed = dt_util.parse_datetime(value)
    assert parsed is not None and parsed.tzinfo
    assert upper is None or parsed <= upper
    return parsed


def validate_connections(payload):
    assert set(payload) == {"schema_version", "instance_id", "sent_at", "report"}
    assert payload["schema_version"] == 1
    report = payload["report"]
    assert set(report) == {
        "report_id",
        "observed_at",
        "observing_since",
        "coverage",
        "total",
        "items",
    }
    assert str(UUID(report["report_id"])) == report["report_id"]
    observed = _time(report["observed_at"], _time(payload["sent_at"]))
    coverage, items = report["coverage"], report["items"]
    assert coverage in {"complete", "partial", "unavailable"}
    assert len(items) <= 500
    if coverage == "complete":
        assert report["total"] == len(items)
    if coverage == "unavailable":
        assert report["total"] is report["observing_since"] is None and not items
    else:
        _time(report["observing_since"], observed)
    identities = set()
    for item in items:
        assert set(item) == {
            "host",
            "port",
            "integration",
            "addresses",
            "first_seen",
            "last_seen",
            "open",
            "hours",
        }
        host, addresses = item["host"], item["addresses"]
        assert host is None or re.fullmatch(r"[a-z0-9_][a-z0-9_.-]{0,252}", host)
        assert 1 <= len(addresses) <= 8 and len(set(addresses)) == len(addresses)
        for address in addresses:
            assert str(ip_address(address)) == address
            assert ip_address(address).is_global
        assert host is not None or len(addresses) == 1
        assert type(item["port"]) is int and 1 <= item["port"] <= 65535
        assert item["integration"] is None or re.fullmatch(
            r"[a-z0-9_]{1,64}", item["integration"]
        )
        _time(item["first_seen"], _time(item["last_seen"], observed))
        assert item["open"] is None or type(item["open"]) is int and item["open"] >= 0
        hours = [_time(entry["hour"], observed) for entry in item["hours"]]
        assert len(set(hours)) == len(hours) <= 24
        assert all(observed - hour < timedelta(hours=25) for hour in hours)
        for entry in item["hours"]:
            assert set(entry) == {"hour", "count"}
            assert type(entry["count"]) is int and entry["count"] >= 1
        identity = (host or addresses[0], item["port"], item["integration"])
        assert identity not in identities
        identities.add(identity)
