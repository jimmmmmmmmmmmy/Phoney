"""Raw-body Ed25519 verification and bounded signed-event deduplication."""

from __future__ import annotations

import base64
import binascii
import hashlib
import time
from collections import OrderedDict

MAX_WEBHOOK_BYTES = 65_536
SIGNATURE_SECONDS = 300


def verify_webhook(body: bytes, timestamp: str, signature: str, public_key: str,
                   *, now: float | None = None) -> bool:
    """Verify the exact timestamp/body bytes before parsing any provider data."""
    if (not isinstance(body, bytes) or len(body) > MAX_WEBHOOK_BYTES
            or not isinstance(timestamp, str) or not timestamp.isascii()
            or not timestamp.isdecimal() or not 1 <= len(timestamp) <= 12
            or not isinstance(signature, str) or len(signature) > 100
            or not isinstance(public_key, str) or len(public_key) > 100):
        return False
    if abs((time.time() if now is None else now) - int(timestamp)) > SIGNATURE_SECONDS:
        return False
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        key = base64.b64decode(public_key, validate=True)
        signed = base64.b64decode(signature, validate=True)
        if len(key) != 32 or len(signed) != 64:
            return False
        Ed25519PublicKey.from_public_bytes(key).verify(signed, timestamp.encode("ascii") + b"|" + body)
    except (ImportError, ValueError, TypeError, binascii.Error):
        return False
    except InvalidSignature:
        return False
    return True


class EventDeduplicator:
    """The webhook route claims an ID before scheduling its one side effect."""

    def __init__(self, *, maximum=4096, ttl=SIGNATURE_SECONDS * 2):
        self.maximum, self.ttl = maximum, ttl
        self.events = OrderedDict()

    def claim(self, event_id: str, body: bytes, *, now=None) -> bool:
        if not isinstance(event_id, str) or not 1 <= len(event_id) <= 128:
            raise ValueError("Invalid event ID")
        now = time.monotonic() if now is None else now
        while self.events and next(iter(self.events.values()))[0] < now - self.ttl:
            self.events.popitem(last=False)
        digest = hashlib.sha256(body).digest()
        previous = self.events.get(event_id)
        if previous:
            if previous[1] != digest:
                raise ValueError("Conflicting event ID")
            return False
        self.events[event_id] = (now, digest)
        while len(self.events) > self.maximum:
            self.events.popitem(last=False)
        return True
