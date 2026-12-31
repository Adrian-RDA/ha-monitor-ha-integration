"""Which internet hosts this Home Assistant process connects to, and for whom.

Three read-only sources; no function of HA, aiohttp or any library is replaced:

* Python's audit hook announces every ``socket.connect`` of the process, including
  short connections of libraries running in worker threads.
* The operating system lists the sockets that are open right now (``psutil``).
* Hostnames come from lookups the process already made: the DNS cache of HA's shared
  HTTP connectors and ``getaddrinfo`` calls.

Only host, address, port, integration domain, times and counts are kept. URLs, paths,
headers and contents never reach this module. Destinations in private, local and other
non-public networks are dropped immediately.
"""

from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Iterable
import contextlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from importlib.metadata import packages_distributions
from ipaddress import ip_address, ip_network
import re
import socket
import sys
import threading
import time
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import DATA_CONNECTOR
from homeassistant.loader import async_get_loaded_integration
import psutil

try:
    from homeassistant.config_entries import current_entry
except ImportError:  # Internal to HA: without it, attribution relies on the stack.
    current_entry = None

WINDOW_HOURS = 6
MAX_DESTINATIONS = 500
MAX_ADDRESSES = 8
MAX_PENDING = 5000
MAX_OWNERS = 2000
MAX_FRAMES = 80
MAX_LOOKUPS_PER_RUN = 20
# aiohttp and asyncio connect right after resolving; older lookups prove little.
LOOKUP_AGE = 30.0

# Protocol assignments of the IETF: Python and the receiver judge parts of them
# differently, and no ordinary service lives there.
_RESERVED = (ip_network("192.0.0.0/24"), ip_network("2001::/23"))
_EVENTS = frozenset({"socket.connect", "socket.getaddrinfo"})
_HOST = re.compile(r"(?=.{1,253}\Z)[a-z0-9_](?:[a-z0-9_.-]*[a-z0-9_])?")
_COMPONENT = re.compile(
    r"[/\\](?:homeassistant[/\\]components|custom_components)[/\\]([a-z0-9_]{1,64})[/\\]"
)
_PACKAGE = re.compile(r"[/\\]site-packages[/\\]([A-Za-z0-9_]+)")
_REQUIREMENT = re.compile(r"[A-Za-z0-9._-]+")

type Owner = tuple[str, str]  # ("integration" | "library", name)


def public_address(value: str) -> str | None:
    """Canonical address when it is reachable on the internet, otherwise None."""
    try:
        parsed = ip_address(value.split("%", 1)[0])
    except ValueError:
        return None
    parsed = getattr(parsed, "ipv4_mapped", None) or parsed
    if (
        not parsed.is_global
        or parsed.is_multicast
        or any(parsed in network for network in _RESERVED)
    ):
        return None
    return str(parsed)


def hostname(value: Any) -> str | None:
    """A plain DNS name; anything else could be an address or carry other content."""
    if isinstance(value, bytes):
        value = value.decode("ascii", "ignore")
    if not isinstance(value, str):
        return None
    value = value.lower().rstrip(".")
    with contextlib.suppress(ValueError):
        ip_address(value.split("%", 1)[0])
        return None
    return value if _HOST.fullmatch(value) else None


@dataclass(slots=True)
class _Connect:
    at: float
    target: str
    port: int
    owner: Owner | None
    host: str | None


@dataclass(slots=True)
class _Destination:
    host: str | None
    port: int
    integration: str | None
    first_seen: datetime
    last_seen: datetime
    addresses: OrderedDict[str, None] = field(default_factory=OrderedDict)
    hours: dict[datetime, int] = field(default_factory=dict)
    open: int = 0


_active: ConnectionObserver | None = None
_installed = False
_local = threading.local()


def _audit(event: str, args: tuple[Any, ...]) -> None:
    # Called for every audited operation of the process, in any thread.
    if event not in _EVENTS or _active is None:
        return
    # An exception raised here would break the connection being observed.
    with contextlib.suppress(Exception):
        _active.audited(event, args)


def _install() -> bool:
    """Python offers no removal; without an active observer the hook returns at once."""
    global _installed
    if not _installed:
        with contextlib.suppress(Exception):
            sys.addaudithook(_audit)
            _installed = True
    return _installed


class ConnectionObserver:
    """Bounded memory; hook callbacks only append, all evaluation happens in collect."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.observing_since: datetime | None = None
        self.hooked = False
        self._pending: deque[_Connect] = deque()
        self._lookups: dict[str, float] = {}
        self._destinations: dict[tuple[str, int, str | None], _Destination] = {}
        # Last known destination of a peer, to describe sockets that are still open.
        self._owners: OrderedDict[tuple[str, int], tuple[str, int, str | None]] = (
            OrderedDict()
        )
        self._files: dict[str, Owner | None] = {}
        self._libraries: dict[str, str | None] = {}
        self._distributions: dict[str, list[str]] | None = None
        self._incomplete_at: datetime | None = None

    # -- Any thread -----------------------------------------------------------

    def audited(self, event: str, args: tuple[Any, ...]) -> None:
        if getattr(_local, "ignore", False):
            return
        now = time.monotonic()
        if event == "socket.getaddrinfo":
            # Blocking libraries connect in the same thread right after the lookup.
            host = hostname(args[0])
            _local.lookup = (host, now)
            if host is not None and len(self._lookups) < MAX_PENDING:
                self._lookups[host] = now
            return
        sock, peer = args
        if (
            sock.family not in (socket.AF_INET, socket.AF_INET6)
            or sock.type != socket.SOCK_STREAM
            or not isinstance(peer, tuple)
            or not 1 <= peer[1] <= 65535
        ):
            return
        target, port = peer[0], peer[1]
        if (address := public_address(target)) is None:
            # Either a local address, or a name that Python resolves while connecting.
            if (address := hostname(target)) is None:
                return
        host, at = getattr(_local, "lookup", (None, 0.0))
        if len(self._pending) >= MAX_PENDING:
            self._incomplete_at = datetime.now(UTC)
            return
        self._pending.append(
            _Connect(
                now,
                address,
                port,
                self._owner(sys._getframe(2)),
                host if now - at <= LOOKUP_AGE else None,
            )
        )

    def _owner(self, frame: Any) -> Owner | None:
        """Nearest integration on the stack, else HA's current entry, else a library."""
        library = None
        for _ in range(MAX_FRAMES):
            if frame is None:
                break
            filename = frame.f_code.co_filename
            if filename not in self._files:
                self._files[filename] = self._classify(filename)
            if (found := self._files[filename]) is not None:
                if found[0] == "integration":
                    return found
                library = library or found
            frame = frame.f_back
        # Set while an entry is set up and inherited by its tasks and timers.
        if current_entry is not None and (entry := current_entry.get()) is not None:
            return ("integration", entry.domain)
        return library

    @staticmethod
    def _classify(filename: str) -> Owner | None:
        if match := _COMPONENT.search(filename):
            return ("integration", match[1])
        match = _PACKAGE.search(filename)
        return ("library", match[1]) if match and match[1] != "homeassistant" else None

    # -- Event loop -----------------------------------------------------------

    @callback
    def start(self) -> None:
        global _active
        if self.observing_since is None:
            self.observing_since = datetime.now(UTC)
            _active = self
            self.hooked = _install()

    @callback
    def stop(self) -> None:
        global _active
        if _active is self:
            _active = None
        self.observing_since = None
        self._pending.clear()
        self._lookups.clear()
        self._destinations.clear()
        self._owners.clear()

    async def async_process(self) -> None:
        """Turn announced connects into destinations while DNS answers are fresh."""
        pending = [self._pending.popleft() for _ in range(len(self._pending))]
        lookups, self._lookups = self._lookups, {}
        if not pending:
            return
        cached = self._cached_hosts()
        unnamed = [
            item
            for item in pending
            if item.host is None and (item.target, item.port) not in cached
        ]
        resolved: dict[str, set[str]] = {}
        if unnamed:
            # Names used by asyncio's own resolver arrive without the answer. Names
            # passed directly to connect() need their address to tell local ones apart.
            wanted = {item.target for item in unnamed if hostname(item.target)}
            wanted.update(
                host
                for host, at in lookups.items()
                if any(0 <= item.at - at <= LOOKUP_AGE for item in unnamed)
            )
            resolved = await self.hass.async_add_executor_job(
                _resolve, sorted(wanted, key=lambda h: -lookups.get(h, 0.0))
            )
        await self._async_map_libraries(
            {
                item.owner[1]
                for item in pending
                if item.owner and item.owner[0] != "integration"
            }
        )
        now, elapsed = datetime.now(UTC), time.monotonic()
        for item in pending:
            self._count(item, cached, resolved, lookups, now, elapsed)

    def _count(
        self,
        item: _Connect,
        cached: dict[tuple[str, int], list[tuple[float, str]]],
        resolved: dict[str, set[str]],
        lookups: dict[str, float],
        now: datetime,
        elapsed: float,
    ) -> None:
        address, host = item.target, item.host
        if name := hostname(address):
            public = sorted(filter(None, map(public_address, resolved.get(name, ()))))
            if not public:
                return
            address, host = public[0], name
        if host is None:
            # Several names can share one address: take the lookup closest in time.
            names = cached.get((address, item.port)) or [
                (lookups.get(name, 0.0), name)
                for name, addresses in resolved.items()
                if address in addresses
            ]
            if names:
                host = min(
                    names, key=lambda entry: (abs(item.at - entry[0]), entry[1])
                )[1]
        integration = None
        if item.owner is not None:
            kind, name = item.owner
            integration = name if kind == "integration" else self._libraries.get(name)
        at = min(now, now - timedelta(seconds=elapsed - item.at))
        destination = self._destination(address, host, item.port, integration, at)
        if destination is not None:
            hour = at.replace(minute=0, second=0, microsecond=0)
            destination.hours[hour] = destination.hours.get(hour, 0) + 1

    def _destination(
        self,
        address: str,
        host: str | None,
        port: int,
        integration: str | None,
        at: datetime,
    ) -> _Destination | None:
        key = (host or address, port, integration)
        if (destination := self._destinations.get(key)) is None:
            if len(self._destinations) >= MAX_DESTINATIONS:
                self._incomplete_at = at
                return None
            destination = self._destinations[key] = _Destination(
                host, port, integration, at, at
            )
        destination.last_seen = max(destination.last_seen, at)
        destination.addresses[address] = None
        destination.addresses.move_to_end(address)
        while len(destination.addresses) > MAX_ADDRESSES:
            destination.addresses.popitem(last=False)
        self._owners[(address, port)] = key
        self._owners.move_to_end((address, port))
        while len(self._owners) > MAX_OWNERS:
            self._owners.popitem(last=False)
        return destination

    @callback
    def _cached_hosts(self) -> dict[tuple[str, int], list[tuple[float, str]]]:
        """Names behind addresses, from the DNS caches of HA's shared connectors."""
        result: dict[tuple[str, int], list[tuple[float, str]]] = {}
        for connector in self.hass.data.get(DATA_CONNECTOR, {}).values():
            # The cache is internal to aiohttp: if it changes, only names are missing.
            with contextlib.suppress(Exception):
                cache = connector._cached_hosts
                for key in list(cache._addrs_rr):
                    if (host := hostname(key[0])) is None:
                        continue
                    for answer in cache.next_addrs(key):
                        if address := public_address(answer["host"]):
                            result.setdefault((address, key[1]), []).append(
                                (cache._timestamps.get(key, 0.0), host)
                            )
        return result

    async def _async_map_libraries(self, libraries: set[str]) -> None:
        """A library belongs to an integration only if exactly one loaded one needs it."""
        missing = libraries - self._libraries.keys()
        if not missing:
            return
        if self._distributions is None:
            self._distributions = {
                package: list(names)
                for package, names in (
                    await self.hass.async_add_executor_job(packages_distributions)
                ).items()
            }
        users: dict[str, set[str]] = {}
        for domain in {name.partition(".")[0] for name in self.hass.config.components}:
            with contextlib.suppress(Exception):
                integration = async_get_loaded_integration(self.hass, domain)
                for requirement in integration.requirements:
                    if match := _REQUIREMENT.match(requirement):
                        users.setdefault(_normalized(match[0]), set()).add(domain)
        for library in missing:
            domains = set().union(
                *(
                    users.get(_normalized(name), set())
                    for name in self._distributions.get(library, ())
                )
            )
            self._libraries[library] = domains.pop() if len(domains) == 1 else None

    async def async_collect(self) -> tuple[datetime, dict[str, Any]]:
        """Every report repeats the window, so a lost upload loses no connections."""
        await self.async_process()
        try:
            sockets = await self.hass.async_add_executor_job(_open_sockets)
        except Exception:
            sockets = None
        now = datetime.now(UTC)
        for destination in self._destinations.values():
            destination.open = 0
        for (address, port), count in (sockets or {}).items():
            host, integration = None, None
            if (key := self._owners.get((address, port))) is not None:
                host = None if key[0] == address else key[0]
                integration = key[2]
            else:
                # Opened before observation began: the name may still be known.
                names = self._cached_hosts().get((address, port))
                host = max(names)[1] if names else None
            if destination := self._destination(address, host, port, integration, now):
                destination.open += count
        oldest = now.replace(minute=0, second=0, microsecond=0) - timedelta(
            hours=WINDOW_HOURS - 1
        )
        for key, destination in list(self._destinations.items()):
            destination.hours = {
                hour: count
                for hour, count in destination.hours.items()
                # A clock set back must not leave entries from the future.
                if oldest <= hour <= now
            }
            destination.last_seen = min(destination.last_seen, now)
            destination.first_seen = min(destination.first_seen, destination.last_seen)
            if not destination.hours and not destination.open:
                del self._destinations[key]
        partial = (
            not self.hooked
            or sockets is None
            or (self._incomplete_at is not None and self._incomplete_at >= oldest)
        )
        items = sorted(
            self._destinations.values(), key=lambda item: item.last_seen, reverse=True
        )
        return now, {
            "coverage": "partial" if partial else "complete",
            "observing_since": min(self.observing_since or now, now).isoformat(),
            "total": None if partial else len(items),
            "items": [
                {
                    "host": item.host,
                    "port": item.port,
                    "integration": item.integration,
                    "addresses": list(reversed(item.addresses)),
                    "first_seen": item.first_seen.isoformat(),
                    "last_seen": item.last_seen.isoformat(),
                    "open": None if sockets is None else item.open,
                    "hours": [
                        {"hour": hour.isoformat(), "count": count}
                        for hour, count in sorted(item.hours.items())
                    ],
                }
                for item in items
            ],
        }


def _normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _resolve(hosts: Iterable[str]) -> dict[str, set[str]]:
    """Executor only. Repeats lookups the process just made, without observing them."""
    result = {}
    _local.ignore = True
    try:
        for host in list(hosts)[:MAX_LOOKUPS_PER_RUN]:
            with contextlib.suppress(OSError, UnicodeError):
                result[host] = {
                    address
                    for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
                    if (address := public_address(str(info[4][0])))
                }
    finally:
        _local.ignore = False
    return result


def _open_sockets() -> dict[tuple[str, int], int]:
    """Executor only. Outgoing sockets of this process, not of the whole machine."""
    connections = psutil.Process().net_connections(kind="tcp")
    listening = {
        item.laddr.port for item in connections if item.status == psutil.CONN_LISTEN
    }
    result: dict[tuple[str, int], int] = {}
    for item in connections:
        if (
            item.status != psutil.CONN_ESTABLISHED
            or not item.raddr
            or item.laddr.port in listening
            or (address := public_address(item.raddr.ip)) is None
        ):
            continue
        key = (address, item.raddr.port)
        result[key] = result.get(key, 0) + 1
    return result
