# Security Report v1 – Sprint 7a

Implemented in 0.6.0. The [Laravel contract](PROTOCOL.md#security-report-v1-sprint-7a) is authoritative. Security is independent of heartbeats, Monitoring Snapshot v2 and Health v1.

## Consent

`security_sections` defaults to an empty list. Each selected section is a separate approval; an empty list collects and sends nothing, and no log handler is attached. Unselected sections are sent as `unsupported`. `security_names` separately approves user names and token labels. The general transmission switch pauses uploads.

Never exported: access tokens, refresh tokens, signing keys, local user or token IDs, headers, user agents, request bodies, requested paths or query strings, configured addresses and networks, log text. Users and tokens carry a SHA-256 key salted with the paired instance UUID, which links a token to its user without exposing HA's identifiers.

## Feasibility: what Home Assistant provides

Checked against the sources of HA **2026.10.4, 2026.11.0 and 2026.12.4**; automated tests run on 2026.10.4 and 2026.12.4, and weekly on the newest stable and beta release.

| Data | Source | Assessment |
| --- | --- | --- |
| Failed logins | Warning of `homeassistant.components.http.ban` | HA fires no event. The start of the message is identical in all three versions. |
| IP bans | `KEY_BAN_MANAGER` of the HTTP app | Bans in force, including those from `ip_bans.yaml` |
| Long-lived tokens | `hass.auth.async_get_users()` and their refresh tokens | Label, creation and lifetime in all versions |
| Last token use | `last_used_at`, `last_used_ip` | **From 2026.12.** Earlier versions only store the moment of creation, so the agent reports `usage_tracking: false` and null. |
| MFA | `hass.auth.async_get_enabled_mfa` | Stable |
| Settings | HTTP app, auth providers, `hass.config` | Fixed checks, listed below |

No HA function is replaced or wrapped. In particular, use of long-lived tokens is not observed on versions that do not record it themselves, because that would require intercepting token validation.

A full HTTP access log is not part of this report. HA's access logger writes complete URLs including signed query strings for every request, including each frontend resource. Its volume and content contradict the data minimization rules, and rejected logins, bans and token use already answer who tried to get in.

## Collection

- **Failed logins:** a logging handler on the ban logger recognizes the warning. The message contains attacker-controlled parts (reverse DNS name, URL, user agent), so address and path are taken from the request being handled, not from the text. The path is reduced to `login`, `token`, `websocket`, `api` or `other` and dropped. Attempts are counted per UTC minute, source and category for 23 hours, in memory only, with at most 1,000 groups. Every report contains the whole window, so a lost upload loses nothing. A restart loses attempts since the last upload; `observing_since` shows the start of observation. A logger level above warning yields `unavailable`; log filters, overflow or an attempt without a request yield `partial`.
- **Meaning:** HA uses the same warning for wrong passwords, wrong MFA codes and requests with an expired or revoked token. A count is not proof of an attack. Behind a reverse proxy that HA does not trust, the source is the proxy.
- **IP bans:** unavailable when banning is disabled in HA. A future `banned_at` becomes null.
- **Tokens:** only `long_lived_access_token`. Issuing a token counts as use in HA, without an address; this is not reported as use.
- **Users:** without system-generated users. `password_login` is false for users who can only sign in through trusted networks.
- **Settings:** `ip_ban` (banning off or no attempt threshold), `trusted_networks` (sign-in without password configured), `trusted_networks_bypass` (login page skipped), `trusted_networks_scope` (public or very large network), `trusted_proxies_scope` (IPv4 prefix below 8, IPv6 below 7), `external_url_tls` (external address without HTTPS, `unknown` when none is set) and `debugger` (`debugpy` loaded). Only `pass`, `fail` or `unknown` leave HA; the server assigns severities.

A failing section becomes `unavailable` without affecting the others. Diagnostics contain coverage and upload status, without addresses, users or tokens.

## Transport

Reports start after HA is fully running and repeat every 300 seconds. The uploader reuses the verified Health worker with its own state, quota and Repairs issue. Limits: 1,000 login groups, 500 bans, 250 tokens, 250 users and 262,144 bytes; trimming marks the section `partial`. HTTP 404 from an older server stops only this upload.
