"""Independent receiver-side checks for Patch v1; no integration validators used."""

import re
from uuid import UUID

CATEGORIES = {"core", "os", "addon", "hacs", "firmware", "other"}


def validate_patch(payload):
    assert set(payload) == {
        "schema_version",
        "instance_id",
        "sent_at",
        "consent",
        "restart_required",
        "offers",
        "reloadable",
        "report",
    }
    consent = payload["consent"]
    assert set(consent) == {"categories", "large", "restart", "actions"}
    assert consent["categories"] or consent["actions"]
    assert set(consent["categories"]) <= CATEGORIES
    assert set(consent["actions"]) <= {"backup", "restart", "reload"}
    assert "reload" in consent["actions"] or not payload["reloadable"]
    for entry in payload["reloadable"]:
        assert set(entry) == {"key", "domain", "name"}
    assert type(consent["large"]) is type(consent["restart"]) is bool
    assert type(payload["restart_required"]) is bool
    assert len(payload["offers"]) <= 200
    for offer in payload["offers"]:
        assert set(offer) == {
            "key",
            "name",
            "category",
            "installed_version",
            "version",
            "breaking",
            "affected",
            "release_url",
        }
        assert re.fullmatch(r"update\.[a-z0-9_]{1,240}", offer["key"])
        assert offer["category"] in consent["categories"]
        assert offer["breaking"] in {
            "repairs",
            "release",
            "notes",
            "none",
            "unknown",
        }
        assert len(offer["affected"]) <= 50
        for change in offer["affected"]:
            assert set(change) == {"version", "title", "general"}
            assert re.fullmatch(r"20[0-9]{2}\.[0-9]{1,2}", change["version"])
            assert 1 <= len(change["title"]) <= 120
            assert type(change["general"]) is bool
        assert offer["release_url"] is None or offer["release_url"].startswith(
            "https://"
        )
    report = payload["report"]
    if report is None:
        return
    assert set(report) == {
        "order_id",
        "state",
        "code",
        "installed_version",
        "restart_required",
    }
    UUID(report["order_id"])
    assert report["state"] in {"claimed", "running", "succeeded", "failed", "refused"}
    assert (report["code"] is None) == (report["state"] not in {"failed", "refused"})
    assert type(report["restart_required"]) is bool
