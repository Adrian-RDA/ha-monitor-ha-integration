"""Approved repair texts from HA's real translation files and issue registry."""

from unittest.mock import patch

from homeassistant.helpers import issue_registry as ir
import pytest

from custom_components.ha_monitor_agent.health import fit_report
from custom_components.ha_monitor_agent.health_collectors import collect_repairs
from custom_components.ha_monitor_agent.repair_texts import (
    async_load_repair_translations,
    repair_texts,
)

from .test_health import make_health


def issue(hass, key="demo", placeholders=None, domain="test", issue_id="demo"):
    ir.async_create_issue(
        hass,
        domain,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=key,
        translation_placeholders=placeholders,
    )
    return ir.async_get(hass).async_get_issue(domain, issue_id)


def texts(hass, placeholders=None, **parts):
    prefix = "component.test.issues.demo."
    return repair_texts(
        issue(hass, placeholders=placeholders),
        {prefix + key.replace("__", "."): value for key, value in parts.items()},
    )


async def test_real_backup_issue_in_system_language_only_with_consent(
    hass, backend, entry
):
    hass.config.language = "de"
    issue(
        hass,
        "automatic_backup_agents_unavailable",
        {"agent_id": "NAS Keller", "backup_settings": "/config/backup/settings"},
        "backup",
    )
    health = await make_health(hass, backend, entry, health_names=True)
    item = health.data["repairs"]["items"][0]
    assert item["name"] is None and "description" not in item
    await health.async_stop()

    health = await make_health(hass, backend, entry, health_repair_texts=True)
    assert health.data["repairs"]["coverage"] == "complete"
    item = health.data["repairs"]["items"][0]
    translations = await async_load_repair_translations(hass)
    title = translations[
        "component.backup.issues.automatic_backup_agents_unavailable.title"
    ]
    assert item["name"] == title.replace("{agent_id}", "NAS Keller")
    assert "Backup" in item["name"] and "location" not in item["name"]
    assert "NAS Keller" in item["description"]
    assert "/config/backup" not in item["description"]
    await health.uploader.async_send_once()
    assert health.uploader.status == "online"
    assert backend.health_requests[-1][0]["report"]["repairs"]["items"] == [item]


async def test_fix_flow_with_link_only_placeholders(hass):
    entry = issue(
        hass, "issue_addon_deprecated_addon", {"addon": "Alt"}, "hassio", "abc"
    )
    name, description = repair_texts(entry, await async_load_repair_translations(hass))
    assert name == "Installed app is deprecated"
    assert description.startswith("App Alt is marked deprecated")
    assert "readme" in description and "{" not in description


def test_links_urls_markup_and_control_characters_are_removed(hass):
    name, description = texts(
        hass,
        {"items": "- [Licht](/config/automation/edit/1)\n- `sensor.a`", "u": "x"},
        title="**Alt**\nund \u202eneu",
        description="Siehe [Hilfe](https://e.org/?t=geheim).\r\n\n\n\n{items}\nhttps://u:p@e.org/a?t=geheim, {u}",
    )
    assert name == "Alt und neu"
    assert description == "Siehe Hilfe.\n\n- Licht\n- sensor.a\n[URL], x"
    assert texts(
        hass,
        title="(https://e.org/(b)?t=geheim)",
        description="[Hilfe](https://e.org/(b)?t=geheim)",
    ) == ("([URL])", "Hilfe")


@pytest.mark.parametrize("text", ["{missing}", "{n, plural, one {a} other {b}}", ""])
def test_unresolved_text_is_null(hass, text):
    assert texts(hass, {"n": "1"}, title=text, description=text) == (None, None)


def test_bounds_and_ambiguous_fix_steps(hass):
    name, description = texts(hass, title="ä" * 121, description="ö" * 1001)
    assert len(name) == 120 and len(description) == 1000
    assert name[-1] == description[-1] == "…"
    steps = {
        "fix_flow__step__a__description": "A",
        "fix_flow__step__b__description": "B",
    }
    assert texts(hass, title="T", **steps) == ("T", None)
    assert texts(hass, title="T", fix_flow__step__a__description="A") == ("T", "A")


async def test_failed_lookup_keeps_findings(hass, backend, entry):
    issue(hass)
    with patch(
        "custom_components.ha_monitor_agent.health.async_load_repair_translations",
        side_effect=RuntimeError("private"),
    ):
        health = await make_health(hass, backend, entry, health_repair_texts=True)
    assert health.data["repairs"]["coverage"] == "complete"
    item = health.data["repairs"]["items"][0]
    assert item["name"] is None and item["description"] is None


def test_byte_limit_drops_texts_before_findings(hass, entry):
    for number in range(3):
        issue(hass, issue_id=f"i{number}")
    translations = {
        "component.test.issues.demo.title": "T",
        "component.test.issues.demo.description": "x" * 1000,
    }
    empty = {"coverage": "complete", "scope": "all", "total": 0, "items": []}
    report = {
        "repairs": collect_repairs(hass, entry.unique_id, translations=translations),
        "config_entries": empty,
        "unavailable_entities": empty,
    }
    fitted = fit_report(report, entry.unique_id, 2500)["repairs"]
    assert fitted["coverage"] == "complete" and len(fitted["items"]) == 3
    assert [item["description"] is None for item in fitted["items"]] == [
        False,
        True,
        True,
    ]
    assert report["repairs"]["items"][2]["description"] is not None
