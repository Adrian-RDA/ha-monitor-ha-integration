# Relay connection: remote access and notifications

Implemented in 0.8.0; relays with their own certificate since 0.8.1. The [Laravel contract](PROTOCOL.md#remote-access-v1-prototype) describes endpoint, tickets and frames.

- `remote.py` asks the monitor for the relay address and a ticket, holds one outbound WebSocket and forwards approved requests to `http://127.0.0.1:<port>` of Home Assistant. `tunnel.py` multiplexes, `tickets.py` verifies. The last two are identical in the relay.
- The option `remote_access` is the consent for the web interface and off by default. Without it, every session is refused.
- Since 0.12.0 the agent also connects while patch management is switched on. The relay can then ask it to send its patch request now instead of within a minute (`NOTIFY`). The notification contains no order, and all checks stay the same. Requests keep a distance of two seconds.
- Without both options, nothing connects.
- Every session needs a ticket signed by the monitor, for this instance, unused and at most one hour long. At most eight sessions run at once.
- Requests carry `X-Forwarded-For` with the visitor's address, so that Home Assistant's IP bans and logs work. Loopback addresses are refused. The relay states the address, so a manipulated relay could lie about it. For this reason the feature refuses to run with login through trusted networks, and "local only" users are not a protection against a manipulated relay.
- The connection is renewed hourly when idle. The monitor then checks the pairing again.
- Reconnects use backoff from 5 to 900 seconds. HTTP 404 and other permanent answers are retried every 15 minutes, and shown under Repairs if remote access is switched on.
- If the monitor names an authority for the relay (`relay_ca`), only that one is trusted, for this connection only. Validity and address are always checked.
- Diagnostics contain state, last error code and the number of sessions, never addresses. Logs name neither paths nor visitors.

Not supported: TLS certificates inside Home Assistant, a `server_host` without 127.0.0.1, WebRTC media.
