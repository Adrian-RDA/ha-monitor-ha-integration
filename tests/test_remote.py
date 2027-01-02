"""Remote access through a real WebSocket with a relay stand-in and a local site."""

import asyncio
import base64
import json
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from homeassistant.helpers import issue_registry as ir
from homeassistant.util.network import ip_network
import pytest
import trustme

from custom_components.ha_monitor_agent.const import DOMAIN
from custom_components.ha_monitor_agent.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.ha_monitor_agent.tunnel import (
    WINDOW_BYTES,
    Frame,
    Mux,
    StreamReset,
)

KEY = Ed25519PrivateKey.generate()


def sign(claims, key=KEY):
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=")
    signature = key.sign(b"ha-monitor-remote-v1." + payload)
    return (
        f"{payload.decode()}.{base64.urlsafe_b64encode(signature).decode().rstrip('=')}"
    )


class RelayStandIn:
    """Speak the relay side of the tunnel."""

    def __init__(self, backend):
        self.backend = backend
        self.connected = asyncio.Event()
        self.answers = asyncio.Queue()
        self.mux = None
        self.connections = 0

    async def handle(self, request):
        assert request.headers["Authorization"] == "Bearer agent.ticket"
        assert request.headers["X-Tunnel-Version"] == "2"
        ws = web.WebSocketResponse()
        await ws.prepare(request)

        async def on_session(kind, value):
            self.answers.put_nowait((kind, value))

        self.mux = Mux(ws, on_session=on_session)
        self.connections += 1
        self.connected.set()
        await self.mux.run()
        return ws

    def claims(self, **changes):
        now = int(time.time())
        return {
            "typ": "session",
            "ins": self.backend.instance_id,
            "sid": uuid4().hex,
            "host": "relay.test",
            "exp": now + 60,
            "end": now + 1800,
            **changes,
        }

    async def session(self, key=KEY, **changes):
        claims = self.claims(**changes)
        await self.mux.send_session(
            Frame.SESSION, {"ticket": sign(claims, key), "client": "192.0.2.7"}
        )
        return claims

    async def answer(self):
        return await asyncio.wait_for(self.answers.get(), 2)

    async def open(self, sid, path="/", method="GET", **changes):
        return await self.mux.open(
            {
                "sid": sid,
                "method": method,
                "path": path,
                "headers": [["Host", "relay.test"], ["X-Forwarded-For", "10.0.0.1"]],
                "client": "192.0.2.7",
                "websocket": False,
                "body": False,
                **changes,
            }
        )


async def read(stream):
    head = await asyncio.wait_for(stream.receive_json(Frame.HEAD), 2)
    body = b""
    while True:
        kind, payload = await asyncio.wait_for(stream.receive(), 2)
        if kind is not Frame.DATA:
            return head, body
        body += payload


@pytest.fixture
async def local(socket_enabled):
    """A stand-in for Home Assistant's own web server."""
    state = SimpleNamespace(released=asyncio.Event(), started=asyncio.Event())

    async def echo(request):
        return web.json_response(
            {
                "path": request.raw_path,
                "for": request.headers.getall("X-Forwarded-For"),
                "proto": request.headers["X-Forwarded-Proto"],
                "host": request.host,
                "body": len(await request.read()),
            },
            headers={"X-Kept": "yes"},
        )

    async def large(_request):
        return web.Response(body=b"x" * (WINDOW_BYTES * 3))

    async def moved(_request):
        raise web.HTTPFound("/elsewhere")

    async def endless(request):
        response = web.StreamResponse()
        await response.prepare(request)
        state.started.set()
        try:
            await asyncio.sleep(60)
        finally:
            state.released.set()
        return response

    async def socket(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            await ws.send_str(message.data)
        state.released.set()
        return ws

    app = web.Application(client_max_size=8 * WINDOW_BYTES)
    app.router.add_get("/large", large)
    app.router.add_get("/moved", moved)
    app.router.add_get("/endless", endless)
    app.router.add_get("/socket", socket)
    app.router.add_route("*", "/{path:.*}", echo)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    state.port = server.port
    yield state
    await server.close()


@pytest.fixture
def http(hass, local):
    settings = SimpleNamespace(
        ssl_certificate=None,
        server_host=None,
        server_port=local.port,
        trusted_proxies=[ip_network("127.0.0.1")],
    )
    with patch.object(hass, "http", settings, create=True):
        yield settings


@pytest.fixture
def relay(backend):
    relay = RelayStandIn(backend)
    backend.relay_handler = relay.handle
    backend.remote_offer = {
        "schema_version": 1,
        "relay_url": backend.url,
        "public_key": base64.b64encode(
            KEY.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        ).decode(),
        "agent_ticket": "agent.ticket",
    }
    return relay


async def start(hass, backend, entry, relay_session=None, **options):
    hass.config_entries.async_update_entry(
        entry, options=options or {"remote_access": True}
    )
    real = backend.session

    def create(_hass, **kwargs):
        # The relay stand-in uses the private test CA, the local site plain HTTP.
        if "middlewares" in kwargs:
            return relay_session or real
        session = ClientSession(**kwargs)
        entry.async_on_unload(session.detach)
        sessions.append(session)
        return session

    sessions = []
    with patch(
        "custom_components.ha_monitor_agent.remote.async_create_clientsession", create
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry.runtime_data.remote


@pytest.fixture
async def remote(hass, backend, entry, http, relay):
    remote = await start(hass, backend, entry)
    await asyncio.wait_for(relay.connected.wait(), 2)
    yield remote
    await remote.async_stop()
    await remote._local.close()


async def test_nothing_connects_by_default(hass, backend, entry, http, relay):
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert not backend.remote_requests and not relay.connections
    assert entry.runtime_data.remote.status == "disabled"


async def connected(remote):
    async with asyncio.timeout(3):
        while remote.status != "connected":  # noqa: ASYNC110
            await asyncio.sleep(0.01)


async def test_monitor_can_ask_for_an_immediate_request(
    hass, backend, entry, http, relay
):
    """Patch management needs the connection, but does not open the web interface."""
    backend.patch_handler = lambda _payload: {}
    http.trusted_proxies = []
    with patch("custom_components.ha_monitor_agent.patches.REQUEST_GAP", 0.2):
        remote = await start(hass, backend, entry, patch_categories=["other"])
        await connected(remote)
        assert backend.remote_requests[0]["remote_access"] is False
        assert not remote.remote_access
        async with asyncio.timeout(3):
            while not backend.patch_requests:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        # Several at once lead to one request, and not before the gap has passed.
        for _ in range(5):
            await relay.mux.send_session(Frame.NOTIFY, {})
        await asyncio.sleep(0.1)
        assert len(backend.patch_requests) == 1
        await asyncio.sleep(0.5)
        assert len(backend.patch_requests) == 2
    sid = (await relay.session())["sid"]
    assert await relay.answer() == (Frame.RESULT, {"sid": sid, "ok": False})
    issues = ir.async_get(hass)
    assert not issues.async_get_issue(DOMAIN, f"remote_blocked_{entry.entry_id}")
    await remote.async_stop()
    await remote._local.close()


async def test_obstacle_keeps_orders_but_refuses_sessions(
    hass, backend, entry, http, relay
):
    http.trusted_proxies = []
    remote = await start(
        hass, backend, entry, patch_categories=["other"], remote_access=True
    )
    await connected(remote)
    assert backend.remote_requests[0]["remote_access"] is False
    await relay.session()
    assert (await relay.answer())[1]["ok"] is False
    assert ir.async_get(hass).async_get_issue(
        DOMAIN, f"remote_blocked_{entry.entry_id}"
    )
    await remote.async_stop()
    await remote._local.close()


async def test_notification_without_patch_management_is_ignored(remote, relay, backend):
    await relay.mux.send_session(Frame.NOTIFY, {})
    await relay.session()
    assert (await relay.answer())[1]["ok"] is True
    assert not backend.patch_requests


async def test_requests_reach_home_assistant(hass, entry, remote, relay):
    sid = (await relay.session())["sid"]
    assert await relay.answer() == (Frame.RESULT, {"sid": sid, "ok": True})
    head, body = await read(await relay.open(sid, "/a%2Fb?c=%20d"))
    assert head["status"] == 200 and ["X-Kept", "yes"] in head["headers"]
    assert json.loads(body) == {
        "path": "/a%2Fb?c=%20d",
        "for": ["192.0.2.7"],
        "proto": "https",
        "host": "relay.test",
        "body": 0,
    }
    # Redirects belong to the browser.
    head, _ = await read(await relay.open(sid, "/moved"))
    assert head["status"] == 302 and ["Location", "/elsewhere"] in head["headers"]
    # More than one window in both directions.
    _, body = await read(await relay.open(sid, "/large"))
    assert len(body) == WINDOW_BYTES * 3
    stream = await relay.open(sid, "/upload", "POST", body=True)
    await stream.send_data(b"y" * (WINDOW_BYTES * 2 + 1))
    await stream.send(Frame.END)
    assert json.loads((await read(stream))[1])["body"] == WINDOW_BYTES * 2 + 1
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["remote_access"] == {
        "enabled": True,
        "connection": True,
        "status": "connected",
        "last_error": None,
        "sessions": 1,
    }


async def test_websocket_and_session_end(remote, relay, local):
    sid = (await relay.session())["sid"]
    await relay.answer()
    stream = await relay.open(sid, "/socket", websocket=True)
    assert (await stream.receive_json(Frame.HEAD))["status"] == 101
    text = "ä" * 100_000
    await stream.send_data(text.encode(), Frame.TEXT)
    parts = []
    while True:
        kind, payload = await asyncio.wait_for(stream.receive(), 2)
        parts.append(payload)
        if kind is Frame.TEXT:
            break
    assert b"".join(parts).decode() == text
    await relay.mux.send_session(Frame.SESSION_END, {"sid": sid})
    await asyncio.wait_for(local.released.wait(), 2)
    assert not remote.sessions
    with pytest.raises(StreamReset):
        await read(await relay.open(sid))


async def test_abandoned_request_is_cancelled(remote, relay, local):
    sid = (await relay.session())["sid"]
    await relay.answer()
    stream = await relay.open(sid, "/endless")
    await asyncio.wait_for(local.started.wait(), 2)
    await stream.reset()
    await asyncio.wait_for(local.released.wait(), 2)


async def test_session_expires_by_itself(remote, relay, local):
    sid = (await relay.session(end=int(time.time()) + 2))["sid"]
    await relay.answer()
    await relay.open(sid, "/endless")
    await asyncio.wait_for(local.released.wait(), 4)
    assert not remote.sessions


async def test_untrusted_tickets_are_refused(remote, relay):
    now = int(time.time())
    await relay.session(key=Ed25519PrivateKey.generate())
    await relay.session(exp=now - 1)
    await relay.session(typ="agent")
    for changes in (
        {"ins": str(uuid4())},
        {"end": now - 1},
        {"end": now + 7200},
    ):
        claims = await relay.session(**changes)
        # The first three were not answered at all.
        assert await relay.answer() == (
            Frame.RESULT,
            {"sid": claims["sid"], "ok": False},
        )
    claims = await relay.session()
    assert (await relay.answer())[1]["ok"] is True
    await relay.session(sid=claims["sid"])
    assert (await relay.answer())[1]["ok"] is False
    assert len(remote.sessions) == 1


@pytest.mark.parametrize("client", ["127.0.0.1", "::1", "nonsense"])
async def test_misleading_visitor_address_is_refused(remote, relay, client):
    sid = (await relay.session())["sid"]
    await relay.answer()
    with pytest.raises(StreamReset):
        await read(await relay.open(sid, client=client))


@pytest.mark.parametrize(
    ("setting", "value", "reason"),
    [
        ("ssl_certificate", "/ssl/cert.pem", "local_tls"),
        ("server_host", ["192.168.1.2"], "server_host"),
        ("trusted_proxies", [], "trusted_proxies"),
    ],
)
async def test_unsuitable_settings(
    hass, backend, entry, http, relay, setting, value, reason
):
    setattr(http, setting, value)
    remote = await start(hass, backend, entry)
    assert (remote.status, remote.last_error) == ("blocked", reason)
    assert not backend.remote_requests
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"remote_blocked_{entry.entry_id}"
    )
    assert issue.translation_placeholders == {"reason": reason}


async def test_trusted_networks_login_blocks(hass, backend, entry, http, relay):
    with patch.object(hass.auth, "get_auth_providers", return_value=[object()]):
        remote = await start(hass, backend, entry)
    assert remote.last_error == "trusted_networks"


async def test_older_server_is_asked_rarely(hass, backend, entry, http, relay):
    backend.remote_offer = None
    with patch("custom_components.ha_monitor_agent.remote.BACKOFF_BASE", 0.001):
        remote = await start(hass, backend, entry)
        await asyncio.sleep(0.1)
    # A temporary failure would have been retried many times by now.
    assert remote.last_error == "http_404" and len(backend.remote_requests) == 1
    await remote.async_stop()


async def test_reconnects_after_a_lost_connection(remote, relay):
    relay.connected.clear()
    with patch("custom_components.ha_monitor_agent.remote.BACKOFF_BASE", 0.01):
        await relay.mux._ws.close()
        await asyncio.wait_for(relay.connected.wait(), 3)
    assert relay.connections == 2


async def test_relay_with_its_own_certificate(hass, backend, entry, http, relay):
    backend.remote_offer["relay_ca"] = backend.ca_pem
    # This session knows public authorities only, like the one of Home Assistant.
    async with ClientSession() as session:
        remote = await start(hass, backend, entry, session)
        # The relay sees the connection slightly before the agent does.
        for _ in range(100):
            if remote.status == "connected":
                break
            await asyncio.sleep(0.02)
        assert (remote.status, relay.connections) == ("connected", 1)
        await remote.async_stop()
        await remote._local.close()


@pytest.mark.parametrize(
    ("authority", "error"),
    [
        (None, "relay_unreachable"),
        (trustme.CA().cert_pem.bytes().decode(), "relay_unreachable"),
        ("broken", "invalid_response"),
        (1, "invalid_response"),
    ],
)
async def test_unverified_relay_is_refused(
    hass, backend, entry, http, relay, authority, error
):
    backend.expected_tls_rejections = 1
    if authority is not None:
        backend.remote_offer["relay_ca"] = authority
    async with ClientSession() as session:
        remote = await start(hass, backend, entry, session)
        for _ in range(100):
            if remote.last_error:
                break
            await asyncio.sleep(0.02)
        assert (remote.last_error, relay.connections) == (error, 0)
        await remote.async_stop()
        await remote._local.close()
    backend.expected_tls_rejections = 0
