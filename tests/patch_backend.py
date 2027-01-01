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
        "offers",
        "report",
    }
    consent = payload["consent"]
    assert set(consent) == {"categories", "large"}
    assert consent["categories"] and set(consent["categories"]) <= CATEGORIES
    assert type(consent["large"]) is bool
    assert len(payload["offers"]) <= 200
    for offer in payload["offers"]:
        assert set(offer) == {
            "key",
            "name",
            "category",
            "installed_version",
            "version",
            "breaking",
            "release_url",
        }
        assert re.fullmatch(r"update\.[a-z0-9_]{1,240}", offer["key"])
        assert offer["category"] in consent["categories"]
        assert offer["breaking"] in {"repairs", "notes", "none", "unknown"}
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
