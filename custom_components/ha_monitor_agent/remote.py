"""The outbound connection to the relay.

It tells the agent when the monitor has an order, and carries Home Assistant's web
interface if remote access is switched on. That option is the consent for it. The agent checks every session ticket itself,
so the relay alone cannot open a session.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import dataclass, field
from ipaddress import ip_address
import logging
import random
import ssl
import time
from typing import TYPE_CHECKING, Any

from aiohttp import (
    ClientError,
    ClientHandlerType,
    ClientRequest,
    ClientResponse,
    ClientSession,
    ClientTimeout,
    ClientWSTimeout,
    DummyCookieJar,
    WSServerHandshakeError,
)
from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util
from multidict import CIMultiDict
from yarl import URL

from .client import (
    AgentError,
    AuthenticationError,
    ProtocolError,
    RemoteOffer,
    TransportError,
    encode_payload,
)
from .const import (
    BACKOFF_BASE,
    BACKOFF_CAP,
    CONF_AGENT_TOKEN,
    CONF_ENABLED,
    CONF_INSTANCE_ID,
    CONF_REMOTE_ACCESS,
    DOMAIN,
    REQUEST_TIMEOUT,
    SCHEMA_VERSION,
)
from .tickets import InvalidTicket, load_public_key, verify
from .tunnel import (
    AGENT_PATH,
    CHUNK_BYTES,
    MAX_MESSAGE_BYTES,
    TUNNEL_VERSION,
    Frame,
    Mux,
    Stream,
    StreamReset,
    forwardable,
    pump_websocket,
)

if TYPE_CHECKING:
    from . import AgentConfigEntry
    from .sender import HeartbeatSender

_LOGGER = logging.getLogger(__name__)

MAX_SESSIONS = 8
MAX_SESSION_SECONDS = 3600
MAX_WS_MESSAGE = 16_777_216
# Reconnecting asks the monitor again, so a revoked pairing ends here at the latest.
# The relay cuts after two hours, which leaves room for a session started just before.
RENEW_SECONDS = 3600
_LOOPBACK = "127.0.0.1"
_ANY = {"0.0.0.0", "::", _LOOPBACK}


async def _reject_redirects(
    request: ClientRequest, handler: ClientHandlerType
) -> ClientResponse:
    """The ticket goes to the relay named by the monitor and nowhere else."""
    response = await handler(request)
    if 300 <= response.status < 400:
        response.close()
        raise ClientError("redirect")
    return response


def _trust(authority: str | None) -> ssl.SSLContext | bool:
    """Verify the relay against the authority named by the monitor, or as usual."""
    if authority is None:
        return True
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        context.load_verify_locations(cadata=authority)
    except (ssl.SSLError, ValueError) as err:  # fmt: skip
        raise ProtocolError("invalid_response") from err
    return context


@dataclass
class RemoteSession:
    """One approved browser session."""

    end: int
    timer: asyncio.TimerHandle
    streams: set[Stream] = field(default_factory=set)


class RemoteAccess:
    """Keep one connection to the relay while any option needs it."""

    def __init__(
        self, hass: HomeAssistant, entry: AgentConfigEntry, heartbeat: HeartbeatSender
    ) -> None:
        self.hass, self.entry, self.heartbeat = hass, entry, heartbeat
        self.status = "disabled"
        self.last_error: str | None = None
        self.sessions: dict[str, RemoteSession] = {}
        self._idle = asyncio.Event()
        self._idle.set()
        self._used: dict[str, int] = {}
        self._mux: Mux | None = None
        self._offer: RemoteOffer | None = None
        self._local: ClientSession | None = None
        self._start_listener = None
        self._task: asyncio.Task[None] | None = None
        self._stopped = False
        entry.async_on_unload(self.async_stop)

    @property
    def enabled(self) -> bool:
        return self.entry.options.get(CONF_ENABLED, True) and (
            self.remote_access or self._receives_orders
        )

    @property
    def remote_access(self) -> bool:
        """Consent for the web interface. Without it, every session is refused."""
        return self.entry.options.get(CONF_REMOTE_ACCESS, False)

    @property
    def _receives_orders(self) -> bool:
        patches = self.heartbeat.patches
        return patches is not None and patches.enabled

    @callback
    def async_start(self) -> None:
        if not self.remote_access:
            self._clear_issue()
        if self.enabled and not self._stopped and self._start_listener is None:
            self.status = "connecting"
            self._start_listener = async_at_started(self.hass, self._at_started)

    @callback
    def _at_started(self, _hass: HomeAssistant) -> None:
        if (
            self._stopped
            or self._task is not None
            or self.hass.state is not CoreState.running
        ):
            return
        self._local = async_create_clientsession(
            self.hass, auto_decompress=False, cookie_jar=DummyCookieJar()
        )
        self._task = self.entry.async_create_background_task(
            self.hass, self._async_run(), "HA Monitor remote access"
        )

    async def async_stop(self) -> None:
        self._stopped = True
        if self._start_listener is not None:
            self._start_listener()
            self._start_listener = None
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self.status = "disabled"

    def _obstacle(self) -> str | None:
        """Name the local setting that makes forwarding impossible or unsafe."""
        http = self.hass.http
        if http.ssl_certificate is not None:
            return "local_tls"
        hosts = http.server_host
        if hosts and not _ANY & set([hosts] if isinstance(hosts, str) else hosts):
            return "server_host"
        # Visitors would skip the login, because the relay names their address.
        if self.hass.auth.get_auth_providers("trusted_networks"):
            return "trusted_networks"
        # Without this, every visitor would look like Home Assistant itself.
        loopback = ip_address(_LOOPBACK)
        if not any(loopback in network for network in http.trusted_proxies):
            return "trusted_proxies"
        return None

    @callback
    def _clear_issue(self) -> None:
        ir.async_delete_issue(
            self.hass, DOMAIN, f"remote_blocked_{self.entry.entry_id}"
        )

    @callback
    def _block(self, reason: str) -> None:
        self.status, self.last_error = "blocked", reason
        self._report(reason)

    @callback
    def _report(self, reason: str) -> None:
        if not self.remote_access:
            # Orders still arrive with the next regular request.
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"remote_blocked_{self.entry.entry_id}",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="remote_blocked",
            translation_placeholders={"reason": reason},
        )

    async def _async_run(self) -> None:
        if self.remote_access and (obstacle := self._obstacle()) is not None:
            if not self._receives_orders:
                self._block(obstacle)
                return
            self._report(obstacle)
        relay = async_create_clientsession(
            self.hass, cookie_jar=DummyCookieJar(), middlewares=(_reject_redirects,)
        )
        failures = 0
        while True:
            started = self.hass.loop.time()
            retry_after = 0.0
            try:
                await self._async_connect(relay)
                self.last_error = None
            except AuthenticationError:
                # The heartbeat reports this and starts the reauthentication.
                self.status, self.last_error = "blocked", "invalid_auth"
                return
            except AgentError as err:
                self.last_error = str(err)
                if isinstance(err, ProtocolError):
                    # Most likely the server does not offer it yet; ask rarely.
                    retry_after = BACKOFF_CAP
                    self._block(self.last_error)
                elif isinstance(err, TransportError):
                    retry_after = err.retry_after or 0.0
            except WSServerHandshakeError as err:
                self.last_error = f"relay_http_{err.status}"
            except (ClientError, TimeoutError):  # fmt: skip
                # Exceptions can contain addresses, so only the kind is kept.
                self.last_error = "relay_unreachable"
            except Exception:
                self.last_error = "internal_error"
                _LOGGER.error("Remote access stopped unexpectedly; it will reconnect")
            if self.status != "blocked":
                self.status = "connecting"
            if self.hass.loop.time() - started > BACKOFF_CAP:
                failures = 0
            delay = min(BACKOFF_CAP, BACKOFF_BASE * 2 ** min(failures, 8))
            failures += 1
            await asyncio.sleep(max(retry_after, delay * random.uniform(0.5, 1)))

    async def _async_connect(self, relay: ClientSession) -> None:
        """Hold one connection until it ends or is due for renewal."""
        body = encode_payload(
            {
                "schema_version": SCHEMA_VERSION,
                "instance_id": self.entry.data[CONF_INSTANCE_ID],
                "sent_at": dt_util.utcnow().isoformat(),
                "remote_access": self.remote_access and self._obstacle() is None,
            }
        )
        offer = await self.heartbeat.client.async_remote(
            body, self.entry.data[CONF_AGENT_TOKEN]
        )
        async with asyncio.timeout(REQUEST_TIMEOUT):
            ws = await relay.ws_connect(
                offer.relay_url + AGENT_PATH,
                headers={
                    "Authorization": f"Bearer {offer.agent_ticket}",
                    "X-Tunnel-Version": str(TUNNEL_VERSION),
                },
                heartbeat=30,
                max_msg_size=MAX_MESSAGE_BYTES,
                ssl=_trust(offer.relay_ca),
                timeout=ClientWSTimeout(ws_close=5),
            )
        self._offer = offer
        self._mux = Mux(ws, on_open=self._async_stream, on_session=self._async_session)
        self.status = "connected"
        if self.remote_access and self._obstacle() is None:
            self._clear_issue()
        renew = asyncio.create_task(self._async_renew(ws))
        try:
            await self._mux.run()
        finally:
            renew.cancel()
            for sid in list(self.sessions):
                self._end(sid)
            self._mux = None
            await ws.close()

    async def _async_renew(self, ws: Any) -> None:
        await asyncio.sleep(RENEW_SECONDS)
        await self._idle.wait()
        await ws.close()

    async def _async_session(self, kind: Frame, value: dict[str, Any]) -> None:
        """Answer a session request, end a closed session or ask for orders."""
        if kind is Frame.NOTIFY:
            if self._receives_orders:
                self.heartbeat.patches.notify()
            return
        if kind is Frame.SESSION_END:
            self._end(str(value.get("sid")))
            return
        if kind is not Frame.SESSION or self._mux is None or self._offer is None:
            return
        try:
            claims = verify(
                str(value.get("ticket")),
                load_public_key(self._offer.public_key),
                "session",
            )
        except (InvalidTicket, ValueError):  # fmt: skip
            # Without a valid ticket there is no trustworthy session id to answer.
            return
        sid, end, now = claims["sid"], claims["end"], int(time.time())
        self._used = {key: until for key, until in self._used.items() if until > now}
        accepted = (
            self.remote_access
            and claims["ins"] == self.entry.data[CONF_INSTANCE_ID]
            and sid not in self._used
            and now < end <= now + MAX_SESSION_SECONDS
            and len(self.sessions) < MAX_SESSIONS
            and self._obstacle() is None
        )
        if accepted:
            self._used[sid] = claims["exp"]
            self._idle.clear()
            self.sessions[sid] = RemoteSession(
                end, self.hass.loop.call_later(end - now, self._end, sid)
            )
            _LOGGER.info("Remote access session started from the monitor")
        await self._mux.send_session(Frame.RESULT, {"sid": sid, "ok": accepted})

    @callback
    def _end(self, sid: str) -> None:
        """Cancel everything that still runs in the session."""
        if (session := self.sessions.pop(sid, None)) is None:
            return
        session.timer.cancel()
        if not self.sessions:
            self._idle.set()
        for stream in list(session.streams):
            stream.close()
        _LOGGER.info("Remote access session ended")

    async def _async_stream(self, stream: Stream) -> None:
        """Forward one browser request to the local Home Assistant."""
        session: RemoteSession | None = None
        try:
            meta = await stream.receive_json(Frame.OPEN)
            session = self.sessions.get(str(meta.get("sid")))
            if session is None or session.end <= time.time():
                return
            session.streams.add(stream)
            task = asyncio.current_task()
            assert task is not None
            stream.on_close = task.cancel
            url, headers = self._request(meta)
            if meta["websocket"]:
                await self._async_websocket(stream, url, headers)
            else:
                await self._async_http(stream, meta, url, headers)
        except StreamReset:
            pass
        except (  # fmt: skip
            ClientError,
            ConnectionError,
            TimeoutError,
            KeyError,
            TypeError,
            ValueError,
        ) as err:
            # Never log the text: the address can contain signed paths.
            _LOGGER.debug("Remote access request failed: %s", type(err).__name__)
        finally:
            stream.on_close = None
            if session is not None:
                session.streams.discard(stream)
            await stream.reset()

    def _request(self, meta: dict[str, Any]) -> tuple[URL, CIMultiDict[str]]:
        path = meta["path"]
        if not isinstance(path, str) or not path.startswith("/"):
            raise ValueError("path")
        client = ip_address(meta["client"])
        if client.is_loopback or client.is_unspecified:
            raise ValueError("client")
        headers: CIMultiDict[str] = CIMultiDict()
        for key, value in meta["headers"]:
            headers.add(key, value)
        headers = CIMultiDict(
            (key, value)
            for key, value in forwardable(headers)
            if not key.lower().startswith("sec-websocket-")
        )
        headers["X-Forwarded-For"] = str(client)
        headers["X-Forwarded-Proto"] = "https"
        return URL(
            f"http://{_LOOPBACK}:{self.hass.http.server_port}{path}", encoded=True
        ), headers

    async def _async_websocket(
        self, stream: Stream, url: URL, headers: CIMultiDict[str]
    ) -> None:
        assert self._local is not None
        try:
            ws = await self._local.ws_connect(
                url,
                headers=headers,
                max_msg_size=MAX_WS_MESSAGE,
                timeout=ClientWSTimeout(ws_close=5),
            )
        except WSServerHandshakeError as err:
            await stream.send_json(Frame.HEAD, {"status": err.status, "headers": []})
            await stream.send(Frame.END)
            return
        await stream.send_json(Frame.HEAD, {"status": 101, "headers": []})
        await pump_websocket(stream, ws, MAX_WS_MESSAGE)

    async def _async_http(
        self,
        stream: Stream,
        meta: dict[str, Any],
        url: URL,
        headers: CIMultiDict[str],
    ) -> None:
        async def body() -> AsyncIterator[bytes]:
            while True:
                kind, payload = await stream.receive()
                if kind is not Frame.DATA:
                    return
                yield payload

        assert self._local is not None
        async with self._local.request(
            meta["method"],
            url,
            headers=headers,
            data=body() if meta["body"] else None,
            allow_redirects=False,
            timeout=ClientTimeout(total=None, connect=REQUEST_TIMEOUT),
            skip_auto_headers=(
                "Accept",
                "Accept-Encoding",
                "Content-Type",
                "User-Agent",
            ),
        ) as response:
            await stream.send_json(
                Frame.HEAD,
                {"status": response.status, "headers": forwardable(response.headers)},
            )
            async for chunk in response.content.iter_chunked(CHUNK_BYTES):
                await stream.send_data(chunk)
        await stream.send(Frame.END)
