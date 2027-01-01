"""Breaking changes from the public release posts."""

from datetime import timedelta
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from homeassistant.util import dt as dt_util
import pytest

from custom_components.ha_monitor_agent import release_posts
from custom_components.ha_monitor_agent.release_posts import (
    ReleasePosts,
    months_between,
    parse_post,
)

CHANGELOG = "---\n[Release notes](/blog/2026/12/02/release-202612/).\n"
POST = """
- [Backward-incompatible changes](#backward-incompatible-changes)

## Backward-incompatible changes

{% details "ESPHome" %}
Text
[ESPHome documentation]: /integrations/esphome/
[Timer list documentation]: /integrations/timer_list/
{% enddetails %}

{% details "MQTT" %}
[MQTT documentation]: /integrations/mqtt/
{% enddetails %}

{% details "Gardena Bluetooth" %}
No link.
{% enddetails %}

{% details "State conditions" %}
Concerns everybody.
{% enddetails %}

If you are a developer

## All changes
[x]: /integrations/hue/
"""


@pytest.mark.parametrize(
    ("installed", "target", "months"),
    [
        ("2026.12.4", "2027.1.0", ["2027.1"]),
        ("2026.11.3", "2027.1.2", ["2026.12", "2027.1"]),
        ("2026.12.1", "2026.12.4", None),
        ("2027.1.0", "2026.12.4", None),
        ("2026.1.0", "2026.12.4", None),
        ("2026.12.4", "2027.1.0b2", None),
        (None, "2027.1.0", None),
    ],
)
def test_months(installed, target, months):
    assert months_between(installed, target) == months


@pytest.mark.parametrize(
    "text",
    [
        "## Something else",
        "## Backward-incompatible changes\n\nA list in another form",
        POST.replace('{% details "MQTT" %}', "{% details MQTT %}"),
    ],
)
def test_changed_structure_is_not_taken_for_no_changes(text):
    assert parse_post(text) is None


class Site:
    """Stands in for the public repository."""

    def __init__(self):
        self.pages = {
            "/changelogs/core-2026.12.markdown": CHANGELOG + "x" * 100_000,
            "/_posts/2026-12-02-release-202612.markdown": POST,
        }
        self.requests = []

    async def answer(self, request):
        self.requests.append(request.path)
        if (text := self.pages.get(request.path)) is None:
            raise web.HTTPNotFound
        return web.Response(text=text)


@pytest.fixture
async def site(hass, socket_enabled):
    site = Site()
    app = web.Application()
    app.router.add_get("/{path:.*}", site.answer)
    server = TestServer(app)
    await server.start_server()
    with patch.object(release_posts, "SOURCE", str(server.make_url("")).rstrip("/")):
        yield site
    await server.close()


async def test_only_used_integrations_and_general_entries(hass, site):
    hass.config.components |= {"esphome", "esphome.sensor"}
    posts = ReleasePosts(hass)
    assert posts.affected(["2026.12"]) is None
    await posts.async_read(["2026.12"])
    assert posts.affected(["2026.12"]) == [
        {"version": "2026.12", "title": "ESPHome", "general": False},
        {"version": "2026.12", "title": "State conditions", "general": True},
    ]
    hass.config.components.add("gardena_bluetooth")
    assert "Gardena Bluetooth" in [c["title"] for c in posts.affected(["2026.12"])]


async def test_posts_are_read_rarely_and_survive_failures(hass, site, freezer):
    posts = ReleasePosts(hass)
    await posts.async_read(["2026.12"])
    await posts.async_read(["2026.12"])
    assert len(site.requests) == 2
    site.pages.clear()
    freezer.move_to(dt_util.utcnow() + timedelta(days=1, minutes=1))
    await posts.async_read(["2026.12"])
    assert len(site.requests) == 3
    assert posts.affected(["2026.12"]) is not None


async def test_missing_post_is_unknown_and_tried_again_later(hass, site, freezer):
    posts = ReleasePosts(hass)
    months = ["2026.12", "2027.1"]
    await posts.async_read(months)
    assert posts.affected(months) is None
    await posts.async_read(months)
    assert len(site.requests) == 3
    site.pages["/changelogs/core-2027.1.markdown"] = CHANGELOG
    freezer.move_to(dt_util.utcnow() + timedelta(hours=1, minutes=1))
    await posts.async_read(months)
    assert len(posts.affected(months)) == 2
