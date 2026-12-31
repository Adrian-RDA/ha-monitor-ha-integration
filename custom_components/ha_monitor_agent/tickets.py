"""Verify tickets signed by the monitor, shared by the agent and the relay.

Neither of them can create a ticket. The relay repository contains an identical copy.
"""

from __future__ import annotations

import base64
import binascii
import json
import time
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

PREFIX = b"ha-monitor-remote-v1."
MAX_TICKET_CHARS = 4096


class InvalidTicket(Exception):
    """The ticket is malformed, forged, expired or meant for something else."""


def _decode(value: str) -> bytes:
    return base64.b64decode(
        value + "=" * (-len(value) % 4), altchars=b"-_", validate=True
    )


def load_public_key(value: str) -> Ed25519PublicKey:
    return Ed25519PublicKey.from_public_bytes(base64.b64decode(value, validate=True))


def verify(ticket: str, key: Ed25519PublicKey, kind: str) -> dict[str, Any]:
    """Return the claims of a currently valid ticket of the given kind."""
    try:
        if len(ticket) > MAX_TICKET_CHARS:
            raise InvalidTicket
        payload, signature = ticket.split(".")
        key.verify(_decode(signature), PREFIX + payload.encode("ascii"))
        claims = json.loads(_decode(payload))
        if not isinstance(claims, dict) or claims["typ"] != kind:
            raise InvalidTicket
        if not isinstance(claims["ins"], str) or type(claims["exp"]) is not int:
            raise InvalidTicket
        if claims["exp"] <= time.time():
            raise InvalidTicket
        if kind == "session" and not (
            isinstance(claims["sid"], str)
            and isinstance(claims["host"], str)
            and type(claims["end"]) is int
        ):
            raise InvalidTicket
    except (InvalidSignature, binascii.Error, KeyError, ValueError) as err:
        raise InvalidTicket from err
    return claims
