# Connections Report v1 – Sprint 7b

Implemented in 0.7.0. The [Laravel contract](PROTOCOL.md#connections-report-v1-sprint-7b) is authoritative. Connections are independent of heartbeats, Monitoring, Health and Security v1.

## Consent

`connections_enabled` defaults to false. While it is off, no hook is installed, nothing is collected and nothing is sent. The general transmission switch pauses uploads.

Recorded per destination: hostname, up to eight addresses, port, integration domain, connections per UTC hour, first and last observation, currently open sockets. Never recorded: destinations that are not globally reachable (private, loopback, link-local, carrier-grade NAT, multicast), URLs, paths, headers, contents, local ports. A value is accepted as hostname only if it is a plain DNS name. Hostnames can still identify an account, for example a personal cloud address; the option text says so.

## Method

Compared for this purpose:

| Method | Result |
| --- | --- |
| Socket list (`psutil`) alone | Misses short connections between two readings and cannot name the integration |
| **Audit hook plus socket list** | **Chosen.** Every connection attempt of the process with its call stack; the socket list adds what is open now, including connections made before observation began |
| Wrapping `aiohttp` (as in ha-security-monitor's optional layer) | Rejected. Exact hostnames, but it replaces private methods in the HTTP path of every integration |

The hook handles `socket.connect` and `socket.getaddrinfo`, only appends to a bounded queue and swallows its own errors, because an exception would break the observed connection. Python offers no way to remove an audit hook: after switching off, it returns immediately until Home Assistant restarts.

### Measured cost

Python 3.14.6, aiohttp 3.14.5, one x86-64 cloud core. This is not a measurement on a Home Assistant device.

| Operation | Cost |
| --- | --- |
| Any other audited operation (file open, import) | about 90 ns more, active or switched off |
| One new HTTP connection including a local test server | 447 µs instead of 407 µs CPU |
| The hook alone per connection | about 4 µs with a shallow stack |
| Evaluating 2,000 connections, once a minute | about 11 ms |
| Reading 400 open sockets, every five minutes in the executor | about 12 ms CPU |

### Hostname

1. DNS cache of HA's shared HTTP connectors, read once a minute. If several names share an address, the lookup closest in time to the connection wins. The cache is internal to aiohttp; if its structure changes, only names are missing.
2. Blocking libraries: the lookup made by the same thread immediately before the connection.
3. asyncio and `httpx`: the event contains the name but not the answer. Only if a connection is still unnamed, at most 20 of the names just looked up are resolved again and compared.

Otherwise `host` is null and the address stands for itself. Reverse DNS is not used, because it names the hosting provider rather than the requested service.

### Integration

1. The nearest `homeassistant/components/…` or `custom_components/…` file on the call stack.
2. HA's `current_entry`, which is set during entry setup and inherited by its tasks and timers.
3. A library on the stack, if exactly one loaded integration requires it.

Otherwise null. A guess is never reported.

## Limits

- Only Home Assistant Core. Add-ons, the Supervisor and child processes such as `ffmpeg` are separate processes.
- Only TCP. UDP, including QUIC and DNS, is not included.
- Attempts are counted, also failed ones. Parallel attempts over IPv4 and IPv6 count separately.
- Connections opened before the agent loads have no integration.
- Counts are kept in memory for six hours and repeated in every report. A restart loses attempts since the last upload.
- At most 500 destinations and 262,144 bytes. Overflow, trimming, a missing hook or an unreadable socket list yield `partial`.

Diagnostics contain status, coverage and the number of destinations, without names or addresses. Reports start after HA is fully running and repeat every 300 seconds with their own state, quota and Repairs issue. HTTP 404 from an older server stops only this upload.
