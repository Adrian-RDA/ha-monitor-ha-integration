"""Connections v1: real audit events and sockets, documentation-safe destinations."""

import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import json
import socket
import sys
from types import SimpleNamespace
from unittest.mock import patch

from homeassistant.config_entries import current_entry
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import DATA_CONNECTOR, async_get_clientsession
from homeassistant.loader import async_get_integration
import psutil
import pytest

from custom_components.ha_monitor_agent import connection_observer as module
from custom_components.ha_monitor_agent.connection_observer import (
    MAX_DESTINATIONS,
    ConnectionObserver,
    hostname,
    public_address,
)
from custom_components.ha_monitor_agent.connections import fit_connections_report
from custom_components.ha_monitor_agent.const import DOMAIN
from custom_components.ha_monitor_agent.diagnostics import (
    async_get_config_entry_diagnostics,
)

# Public resolver addresses; nothing in this file contacts them.
ONE, TWO, SIX = "1.1.1.1", "8.8.8.8", "2606:4700:4700::1111"


def announce(peer, port=443, kind=socket.SOCK_STREAM):
    """The event CPython raises before connecting, without connecting."""
    family = socket.AF_INET6 if ":" in peer else socket.AF_INET
    sock = SimpleNamespace(family=family, type=kind)
    sys.audit("socket.connect", sock, (peer, port))


def run_from(path, function=announce, *args):
    """Call a function from code that appears to live in the given file."""
    scope = {"function": function, "args": args}
    exec(compile("function(*args)", path, "exec"), scope)


@contextmanager
def sockets(value):
    with patch.object(module, "_open_sockets", return_value=value):
        yield


@pytest.fixture
def observer(hass):
    observer = ConnectionObserver(hass)
    observer.start()
    with sockets({}):
        yield observer
    observer.stop()


async def items(observer):
    return (await observer.async_collect())[1]["items"]


async def wait_connections(hass, backend, entry):
    await asyncio.wait_for(backend.connections_started.wait(), 2)
    async with entry.runtime_data.connections.uploader._send_lock:
        pass
    await hass.async_block_till_done()
    backend.connections_started.clear()


async def start(hass, backend, entry):
    hass.config_entries.async_update_entry(entry, options={"connections_enabled": True})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_connections(hass, backend, entry)
    return entry.runtime_data.connections


async def test_nothing_is_observed_or_sent_by_default(hass, backend, entry):
    with patch.object(sys, "addaudithook") as install:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    connections = entry.runtime_data.connections
    announce(ONE)
    await connections.async_collect()
    install.assert_not_called()
    assert module._active is None and connections.data is None
    assert not backend.connections_requests


async def test_report_lifecycle_and_diagnostics(hass, backend, entry):
    connections = await start(hass, backend, entry)
    run_from("/x/homeassistant/components/weather_cloud/api.py", announce, ONE)
    # Between two reports, the minute timer only evaluates.
    connections._tick(None)
    await connections._task
    assert connections.observer._destinations and len(backend.connections_requests) == 1
    connections._next_report = connections.uploader._next_attempt = None
    connections._tick(None)
    await connections._task
    await connections.uploader.async_send_once()
    first, second = (item[0]["report"] for item in backend.connections_requests)
    assert first["report_id"] != second["report_id"] and first["items"] == []
    assert [(i["addresses"], i["integration"]) for i in second["items"]] == [
        ([ONE], "weather_cloud")
    ]
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["connections"]["destinations"] == 1
    text = json.dumps(diagnostics, default=str)
    assert ONE not in text and "weather_cloud" not in text


async def test_unload_ends_observation_and_forgets_destinations(hass, backend, entry):
    connections = await start(hass, backend, entry)
    announce(ONE)
    assert connections.observer._pending
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert module._active is None
    announce(ONE)
    assert not connections.observer._pending and not connections.observer._destinations


async def test_older_server_stops_only_connections(hass, backend, entry):
    backend.connections_responses.append(404)
    connections = await start(hass, backend, entry)
    assert connections.uploader.status == "blocked"
    assert ir.async_get(hass).async_get_issue(
        DOMAIN, f"connections_blocked_{entry.entry_id}"
    )
    assert entry.runtime_data.status == "online"


async def test_failed_collection_is_reported_as_unavailable(hass, backend, entry):
    with patch.object(
        ConnectionObserver, "async_collect", side_effect=RuntimeError(backend.token)
    ):
        await start(hass, backend, entry)
    report = backend.connections_requests[0][0]["report"]
    assert report["coverage"] == "unavailable" and report["items"] == []


async def test_only_tcp_to_public_addresses_is_kept(observer):
    for peer in ("192.168.1.5", "127.0.0.1", "10.0.0.1", "100.64.0.1", "fe80::1"):
        announce(peer)
    announce(TWO, 53, socket.SOCK_DGRAM)
    announce(ONE)
    announce(f"::ffff:{ONE}")
    announce(SIX)
    result = await items(observer)
    assert {(i["addresses"][0], i["hours"][0]["count"]) for i in result} == {
        (ONE, 2),
        (SIX, 1),
    }


async def test_attribution_prefers_stack_then_entry_then_unique_library(
    hass, observer, entry
):
    custom = "/config/custom_components/fake_cloud/api.py"
    run_from(custom, announce, ONE, 1)
    # The nearest integration counts, not the platform that called it.
    run_from(
        "/x/homeassistant/components/sensor/a.py", run_from, custom, announce, ONE, 2
    )
    token = current_entry.set(SimpleNamespace(domain="polling_cloud"))
    announce(ONE, 3)
    current_entry.reset(token)
    library = "/x/site-packages/fake_lib/client.py"
    run_from(library, announce, ONE, 4)
    run_from("/x/site-packages/shared_lib/client.py", announce, ONE, 5)
    announce(ONE, 6)

    hass.config.components.update({"alpha", "beta"})
    requirements = {"alpha": ["Fake.Lib==1.0", "shared>=2"], "beta": ["shared>=2"]}

    def loaded(_hass, domain):
        return SimpleNamespace(requirements=requirements[domain])

    with (
        patch.object(module, "async_get_loaded_integration", loaded),
        patch.object(
            module,
            "packages_distributions",
            return_value={"fake_lib": ["fake-lib"], "shared_lib": ["shared"]},
        ),
    ):
        result = {i["port"]: i["integration"] for i in await items(observer)}
    assert result == {
        1: "fake_cloud",
        2: "fake_cloud",
        3: "polling_cloud",
        4: "alpha",
        5: None,
        6: None,
    }


async def test_hostname_from_the_shared_connector_without_new_lookup(hass, observer):
    async_get_clientsession(hass)
    connector = next(iter(hass.data[DATA_CONNECTOR].values()))
    answer = [{"host": ONE, "port": 443}, {"host": TWO, "port": 443}]
    connector._cached_hosts.add(("Api.Example.com", 443), answer)
    announce(ONE)
    announce(TWO)
    announce(TWO, 8443)
    with patch.object(module, "_resolve", return_value={}) as resolve:
        result = {(i["host"], i["port"]): i for i in await items(observer)}
    assert result[("api.example.com", 443)]["addresses"] == [TWO, ONE]
    assert result[("api.example.com", 443)]["hours"][0]["count"] == 2
    assert result[(None, 8443)]["addresses"] == [TWO]
    assert resolve.call_args.args == ([],)
    # Reading must leave the cache usable for aiohttp.
    cached = connector._cached_hosts.next_addrs(("Api.Example.com", 443))
    assert {entry["host"] for entry in cached} == {ONE, TWO}


async def test_shared_address_takes_the_lookup_closest_to_the_connection(
    hass, observer
):
    async_get_clientsession(hass)
    cache = next(iter(hass.data[DATA_CONNECTOR].values()))._cached_hosts
    announce(ONE)
    at = observer._pending[0].at
    for name, moment in (("old.example.com", at - 60), ("used.example.com", at)):
        cache.add((name, 443), [{"host": ONE, "port": 443}])
        cache._timestamps[(name, 443)] = moment
    assert [i["host"] for i in await items(observer)] == ["used.example.com"]


async def test_blocking_library_uses_the_lookup_of_its_own_thread(hass, observer):
    def blocking():
        sys.audit("socket.getaddrinfo", "mail.example.com", 25, 0, 0, 0)
        announce(ONE, 25)
        # A literal address must not inherit the previous name.
        sys.audit("socket.getaddrinfo", TWO, 25, 0, 0, 0)
        announce(TWO, 25)

    await hass.async_add_executor_job(blocking)
    with patch.object(module, "_resolve", return_value={}):
        result = {i["addresses"][0]: i["host"] for i in await items(observer)}
    assert result == {ONE: "mail.example.com", TWO: None}


async def test_asyncio_lookups_are_repeated_only_for_unnamed_connections(
    hass, observer
):
    def lookup(host, *_args, **_kwargs):
        sys.audit("socket.getaddrinfo", host, None, 0, 0, 0)
        peer = {"cloud.example.com": ONE, "named.example.com": TWO}.get(host)
        if peer is None:
            return [(0, 0, 0, "", ("192.168.1.9", 0))]
        return [(0, 0, 0, "", (peer, 0))]

    with patch.object(module.socket, "getaddrinfo", lookup):
        await hass.async_add_executor_job(lookup, "cloud.example.com")
        assert await items(observer) == []
        await hass.async_add_executor_job(lookup, "cloud.example.com")
        announce(ONE)
        announce("named.example.com")
        announce("printer.local")
        result = {i["host"]: i["addresses"] for i in await items(observer)}
    assert result == {"cloud.example.com": [ONE], "named.example.com": [TWO]}
    # The agent's own lookups are not observed.
    assert not observer._lookups


async def test_open_sockets_extend_known_and_reveal_earlier_connections(
    observer, freezer
):
    run_from("/x/homeassistant/components/push_cloud/api.py", announce, ONE, 8883)
    with sockets({(ONE, 8883): 1, (TWO, 443): 2}):
        result = {i["addresses"][0]: i for i in await items(observer)}
        assert result[ONE]["integration"] == "push_cloud" and result[ONE]["open"] == 1
        assert result[TWO]["integration"] is None and result[TWO]["open"] == 2
        assert result[TWO]["hours"] == []
        # Long after the connect itself left the window, the open socket still counts.
        freezer.tick(timedelta(hours=30))
        result = {i["addresses"][0]: i for i in await items(observer)}
        assert result[ONE]["open"] == 1 and result[ONE]["hours"] == []
    assert await items(observer) == []


async def test_clock_set_back_leaves_no_times_from_the_future(observer, freezer):
    freezer.move_to("2026-12-31 12:10:00+00:00")
    announce(ONE)
    await observer.async_process()
    freezer.move_to("2026-12-31 10:10:00+00:00")
    with sockets({(ONE, 443): 1}):
        observed, report = await observer.async_collect()
    item = report["items"][0]
    assert item["hours"] == [] and item["open"] == 1
    assert item["first_seen"] == item["last_seen"] == observed.isoformat()
    assert report["observing_since"] <= observed.isoformat()


async def test_unreadable_sockets_and_overflow_are_partial(observer):
    announce(ONE)
    with patch.object(module, "_open_sockets", side_effect=psutil.AccessDenied):
        _, report = await observer.async_collect()
    assert report["coverage"] == "partial" and report["total"] is None
    assert report["items"][0]["open"] is None
    assert (await observer.async_collect())[1]["coverage"] == "complete"
    for port in range(1, MAX_DESTINATIONS + 5):
        announce(ONE, port)
    _, report = await observer.async_collect()
    assert report["coverage"] == "partial"
    assert len(report["items"]) == MAX_DESTINATIONS


async def test_hook_never_raises_into_a_connection(observer):
    with patch.object(ConnectionObserver, "audited", side_effect=RuntimeError):
        announce(ONE)
    sys.audit("socket.connect", None, None)


async def test_real_connection_through_the_loop_is_announced(
    hass, observer, socket_enabled
):
    """The actual CPython event, with loopback treated as public for this test."""
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    with patch.object(module, "public_address", lambda value: value):
        _, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.close()
    server.close()
    assert [(p.target, p.port) for p in observer._pending] == [("127.0.0.1", port)]


def test_open_sockets_exclude_local_peers_and_incoming_connections():
    def conn(local, peer, status=psutil.CONN_ESTABLISHED):
        address = SimpleNamespace(ip=peer[0], port=peer[1]) if peer else ()
        return SimpleNamespace(
            laddr=SimpleNamespace(ip="192.168.1.2", port=local),
            raddr=address,
            status=status,
        )

    listed = [
        conn(8123, None, psutil.CONN_LISTEN),
        conn(8123, (TWO, 50000)),
        conn(40001, (ONE, 443)),
        conn(40002, (ONE, 443)),
        conn(40003, ("192.168.1.9", 443)),
        conn(40004, (TWO, 443), psutil.CONN_TIME_WAIT),
    ]
    with patch.object(psutil.Process, "net_connections", return_value=listed):
        assert module._open_sockets() == {(ONE, 443): 2}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("API.Example.com.", "api.example.com"),
        (b"api.example.com", "api.example.com"),
        ("1.1.1.1", None),
        ("fe80::1%eth0", None),
        ("https://user:secret@example.com/?token=x", None),
        ("user@example.com", None),
        ("a" * 254, None),
        ("", None),
        (None, None),
    ],
)
def test_hostname_accepts_plain_names_only(value, expected):
    assert hostname(value) == expected


def test_public_address():
    assert public_address("::ffff:1.1.1.1") == ONE
    # Global for Python, but not for the receiver, which would reject the report.
    assert public_address("2001:20::1") is public_address("192.0.0.9") is None
    assert public_address("224.0.0.1") is public_address("example.com") is None


def test_oversized_report_drops_the_oldest_destinations_visibly():
    now = datetime.now(UTC).isoformat()
    report = {
        "report_id": "x" * 36,
        "observed_at": now,
        "coverage": "complete",
        "observing_since": now,
        "total": 500,
        "items": [{"host": "h" * 200, "port": port} for port in range(500)],
    }
    fitted = fit_connections_report(report, "x" * 36, 50_000)
    assert len(json.dumps(fitted, separators=(",", ":"))) <= 50_000
    assert fitted["coverage"] == "partial" and fitted["total"] == 500
    assert fitted["items"] == report["items"][: len(fitted["items"])] != []
    assert len(report["items"]) == 500


async def test_loaded_integration_requirements_are_readable(hass, observer):
    """The real loader API used for library attribution."""
    await async_get_integration(hass, DOMAIN)
    hass.config.components.add(DOMAIN)
    with patch.object(
        module, "packages_distributions", return_value={"psutil": ["psutil"]}
    ):
        run_from("/x/site-packages/psutil/_x.py", announce, ONE)
        assert [i["integration"] for i in await items(observer)] == [DOMAIN]
