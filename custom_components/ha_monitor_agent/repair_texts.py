"""Approved repair titles and descriptions as bounded plain text."""

from __future__ import annotations

from collections.abc import Mapping
import re
import unicodedata

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.translation import async_get_translations

MAX_TITLE = 120
MAX_DESCRIPTION = 1000

# Balanced parentheses belong to the target; cutting at the first one would leak its rest.
_LINK = re.compile(r"!?\[([^\]]*)\]\((?:[^()]|\([^()]*\))*\)")
_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://\S*[^\s).,;:!?>\]]", re.IGNORECASE)
_PLACEHOLDER = re.compile(r"\{\s*(\w+)\s*\}")


async def async_load_repair_translations(hass: HomeAssistant) -> dict[str, str]:
    """Load issue texts in HA's language, with HA's own English fallback."""
    domains = {
        issue.domain for issue in ir.async_get(hass).issues.values() if issue.active
    }
    if not domains:
        return {}
    return await async_get_translations(hass, hass.config.language, "issues", domains)


def _plain(
    template: str | None, placeholders: Mapping[str, str], limit: int, *, lines: bool
) -> str | None:
    """Render without link targets or URLs, which can carry private query data."""
    if not template:
        return None
    # Targets are dropped first, so placeholders used only as targets may be missing.
    template = _LINK.sub(r"\1", template)
    if any(name not in placeholders for name in _PLACEHOLDER.findall(template)) or (
        "{" in _PLACEHOLDER.sub("", template)
    ):
        return None
    text = _PLACEHOLDER.sub(lambda match: str(placeholders[match[1]]), template)
    text = _URL.sub("[URL]", _LINK.sub(r"\1", text))
    text = text.replace("**", "").replace("`", "")
    text = "\n".join(
        "".join(
            char
            for char in " ".join(line.split())
            if unicodedata.category(char)[0] != "C"
        )
        for line in text.splitlines()
    ).strip()
    text = re.sub(r"\n{3,}", "\n\n", text) if lines else " ".join(text.split())
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text or None


def _description(prefix: str, translations: Mapping[str, str]) -> str | None:
    """Fixable issues keep their explanation in the first step of the fix flow."""
    if text := translations.get(f"{prefix}.description"):
        return text
    steps = f"{prefix}.fix_flow.step."
    for step in ("init", "confirm", "fix_menu"):
        if text := translations.get(f"{steps}{step}.description"):
            return text
    others = [
        key
        for key in translations
        if key.startswith(steps) and key.endswith(".description")
    ]
    # Several unknown steps have no reliable order, so none is presented as the cause.
    return translations[others[0]] if len(others) == 1 else None


def repair_texts(
    issue: ir.IssueEntry, translations: Mapping[str, str]
) -> tuple[str | None, str | None]:
    """Never raise: a missing or unusable text must not hide the finding itself."""
    try:
        key = issue.translation_key or issue.issue_id
        prefix = f"component.{issue.domain}.issues.{key}"
        placeholders = issue.translation_placeholders or {}
        return (
            _plain(
                translations.get(f"{prefix}.title"),
                placeholders,
                MAX_TITLE,
                lines=False,
            ),
            _plain(
                _description(prefix, translations),
                placeholders,
                MAX_DESCRIPTION,
                lines=True,
            ),
        )
    except Exception:
        return None, None
