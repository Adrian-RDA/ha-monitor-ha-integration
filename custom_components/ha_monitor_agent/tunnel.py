"""Multiplexed streams over one WebSocket, shared by the agent and the relay.

The relay repository contains an identical copy of this file. Change both together
and raise TUNNEL_VERSION when the frames are no longer compatible.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from enum import IntEnum
import json
import struct
from typing import Any

from aiohttp import ClientWebSocketResponse, WSMsgType, web

TUNNEL_VERSION = 2
AGENT_PATH = "/.ha-monitor/agent"
CHUNK_BYTES = 65_536
MAX_FRAME_BYTES = CHUNK_BYTES + 5
# aiohttp already refuses a message of exactly the configured size.
MAX_MESSAGE_BYTES = MAX_FRAME_BYTES + 1
# Unread bytes per stream. Small frames count as more, so that their number is bounded too.
WINDOW_BYTES = 1_048_576
MIN_FRAME_COST = 256
MAX_STREAMS = 128
MAX_CONTROL_FRAMES = 16

_HEADER = struct.Struct(">BI")
_CREDIT = struct.Struct(">I")

HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
FORWARDING_HEADERS = frozenset(
    {
        "forwarded",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-port",
        "x-forwarded-proto",
        "x-real-ip",
    }
)


class Frame(IntEnum):
    """Frame types. Stream 0 carries the session messages."""

    OPEN = 1
    HEAD = 2
    DATA = 3
    END = 4
    RESET = 5
    WINDOW = 6
    TEXT = 7
    BINARY = 8
    CLOSE = 9
    SESSION = 10
    RESULT = 11
    SESSION_END = 12
    # Relay to agent: ask the monitor for orders now. Carries no order itself.
    NOTIFY = 13


_PAYLOAD = frozenset({Frame.DATA, Frame.TEXT, Frame.BINARY})
_SESSION = frozenset({Frame.SESSION, Frame.RESULT, Frame.SESSION_END, Frame.NOTIFY})


class StreamReset(Exception):
    """The peer, a limit or the end of the connection closed the stream."""


def forwardable(headers: Any) -> list[list[str]]:
    """Return end-to-end headers only; proxies state the client separately."""
    named = {
        name.strip().lower()
        for value in headers.getall("Connection", [])
        for name in value.split(",")
    }
    drop = HOP_HEADERS | FORWARDING_HEADERS | named
    return [[key, value] for key, value in headers.items() if key.lower() not in drop]


def _cost(payload: bytes) -> int:
    return max(len(payload), MIN_FRAME_COST)


def _json(payload: bytes) -> dict[str, Any]:
    value = json.loads(payload)
    if not isinstance(value, dict):
        raise ValueError("object expected")
    return value


class Stream:
    """One HTTP exchange or WebSocket with credit-based flow control."""

    def __init__(self, mux: Mux, stream_id: int) -> None:
        self._mux = mux
        self.id = stream_id
        self.closed = False
        # Lets a handler that waits for something else notice the end of the stream.
        self.on_close: Callable[[], object] | None = None
        self._inbox: asyncio.Queue[tuple[Frame, bytes] | None] = asyncio.Queue()
        self._control = 0
        self._unread = 0
        self._consumed = 0
        self._credit = WINDOW_BYTES
        self._writable = asyncio.Event()
        self._writable.set()

    async def send(self, kind: Frame, payload: bytes = b"") -> None:
        """Send one frame; payload frames wait until the peer has read enough."""
        if kind in _PAYLOAD:
            cost = _cost(payload)
            while self._credit < cost and not self.closed:
                self._writable.clear()
                await self._writable.wait()
            self._credit -= cost
        if self.closed:
            raise StreamReset
        await self._mux.send(kind, self.id, payload)

    async def send_json(self, kind: Frame, value: dict[str, Any]) -> None:
        await self.send(kind, json.dumps(value, separators=(",", ":")).encode())

    async def send_data(self, data: bytes, final: Frame | None = None) -> None:
        """Send body bytes, or one WebSocket message ending in TEXT or BINARY."""
        view = memoryview(data)
        offset = 0
        while len(view) - offset > CHUNK_BYTES:
            await self.send(Frame.DATA, bytes(view[offset : offset + CHUNK_BYTES]))
            offset += CHUNK_BYTES
        if final is not None or offset < len(view):
            await self.send(final or Frame.DATA, bytes(view[offset:]))

    async def receive(self) -> tuple[Frame, bytes]:
        """Return the next frame and give the peer credit for what was read."""
        item = await self._inbox.get()
        if item is None:
            self._inbox.put_nowait(None)
            raise StreamReset
        kind, payload = item
        if kind in _PAYLOAD:
            cost = _cost(payload)
            self._unread -= cost
            self._consumed += cost
            if self._consumed >= WINDOW_BYTES // 2 and not self.closed:
                consumed, self._consumed = self._consumed, 0
                await self._mux.send(Frame.WINDOW, self.id, _CREDIT.pack(consumed))
        else:
            self._control -= 1
        return kind, payload

    async def receive_json(self, kind: Frame) -> dict[str, Any]:
        """Require one specific JSON frame."""
        received, payload = await self.receive()
        if received is not kind:
            await self.reset()
            raise StreamReset
        try:
            return _json(payload)
        except ValueError as err:
            await self.reset()
            raise StreamReset from err

    def feed(self, kind: Frame, payload: bytes) -> bool:
        """Queue a received frame; false when the peer ignores the limits."""
        if kind is Frame.WINDOW:
            if len(payload) != _CREDIT.size:
                return False
            self._credit = min(WINDOW_BYTES, self._credit + _CREDIT.unpack(payload)[0])
            self._writable.set()
            return True
        if kind in _PAYLOAD:
            self._unread += _cost(payload)
            if self._unread > WINDOW_BYTES:
                return False
        else:
            self._control += 1
            if self._control > MAX_CONTROL_FRAMES:
                return False
        self._inbox.put_nowait((kind, payload))
        return True

    def close(self) -> None:
        """Release both directions; frames already received stay readable."""
        if not self.closed:
            self.closed = True
            self._mux.streams.pop(self.id, None)
            self._inbox.put_nowait(None)
            self._writable.set()
            if self.on_close is not None:
                self.on_close()

    async def reset(self) -> None:
        """Tell the peer to stop, then release the stream."""
        if not self.closed:
            self.close()
            with suppress(ConnectionError, RuntimeError):
                await self._mux.send(Frame.RESET, self.id)


class Mux:
    """Read one WebSocket and distribute its frames. Only the relay opens streams."""

    def __init__(
        self,
        ws: ClientWebSocketResponse | web.WebSocketResponse,
        *,
        on_open: Callable[[Stream], Awaitable[None]] | None = None,
        on_session: Callable[[Frame, dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        self._ws = ws
        self._on_open = on_open
        self._on_session = on_session
        self.streams: dict[int, Stream] = {}
        self._next_id = 0
        self._tasks: set[asyncio.Task[None]] = set()

    async def send(self, kind: Frame, stream_id: int, payload: bytes = b"") -> None:
        await self._ws.send_bytes(_HEADER.pack(kind, stream_id) + payload)

    async def send_session(self, kind: Frame, value: dict[str, Any]) -> None:
        await self.send(kind, 0, json.dumps(value, separators=(",", ":")).encode())

    async def open(self, meta: dict[str, Any]) -> Stream:
        """Start a stream towards the agent."""
        if len(self.streams) >= MAX_STREAMS:
            raise StreamReset
        self._next_id += 1
        stream = Stream(self, self._next_id)
        self.streams[stream.id] = stream
        try:
            await stream.send_json(Frame.OPEN, meta)
        except BaseException:
            stream.close()
            raise
        return stream

    async def run(self) -> None:
        """Process frames until the connection ends, then release every stream."""
        try:
            async for message in self._ws:
                if message.type is not WSMsgType.BINARY:
                    break
                if not await self._receive(message.data):
                    break
        finally:
            for stream in list(self.streams.values()):
                stream.close()
            for task in list(self._tasks):
                task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _receive(self, data: bytes) -> bool:
        """Return false for frames that no valid peer sends."""
        if not _HEADER.size <= len(data) <= MAX_FRAME_BYTES:
            return False
        number, stream_id = _HEADER.unpack_from(data)
        payload = data[_HEADER.size :]
        try:
            kind = Frame(number)
        except ValueError:
            return False
        if kind in _SESSION:
            if stream_id != 0 or self._on_session is None:
                return False
            try:
                value = _json(payload)
            except ValueError:
                return False
            await self._on_session(kind, value)
            return True
        stream = self.streams.get(stream_id)
        if kind is Frame.OPEN:
            if self._on_open is None or stream is not None or stream_id == 0:
                return False
            stream = Stream(self, stream_id)
            if len(self.streams) >= MAX_STREAMS:
                await stream.reset()
                return True
            self.streams[stream_id] = stream
            stream.feed(kind, payload)
            task = asyncio.create_task(self._on_open(stream))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        elif stream is None:
            # Frames may still be on their way after one side closed the stream.
            return True
        elif kind is Frame.RESET:
            stream.close()
        elif not stream.feed(kind, payload):
            await stream.reset()
        return True


async def pump_websocket(
    stream: Stream, ws: ClientWebSocketResponse | web.WebSocketResponse, limit: int
) -> None:
    """Connect a WebSocket with a stream until either side closes."""

    async def outgoing() -> None:
        async for message in ws:
            if message.type is WSMsgType.TEXT:
                await stream.send_data(message.data.encode(), Frame.TEXT)
            elif message.type is WSMsgType.BINARY:
                await stream.send_data(message.data, Frame.BINARY)
            else:
                break
        await stream.send_json(Frame.CLOSE, {"code": ws.close_code or 1000})

    async def incoming() -> None:
        parts: list[bytes] = []
        size = 0
        while True:
            kind, payload = await stream.receive()
            if kind is Frame.CLOSE:
                code = _json(payload).get("code")
                # Only codes that an application may send are passed on.
                valid = type(code) is int and (code == 1000 or 3000 <= code <= 4999)
                await ws.close(code=code if valid else 1000)
                return
            parts.append(payload)
            size += len(payload)
            if size > limit:
                await ws.close(code=1009)
                return
            if kind is Frame.TEXT:
                await ws.send_str(b"".join(parts).decode())
            elif kind is Frame.BINARY:
                await ws.send_bytes(b"".join(parts))
            elif kind is Frame.DATA:
                continue
            else:
                return
            parts, size = [], 0

    tasks = [asyncio.create_task(outgoing()), asyncio.create_task(incoming())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if not ws.closed:
            with suppress(ConnectionError, RuntimeError):
                await ws.close(code=1001)
        await stream.reset()
