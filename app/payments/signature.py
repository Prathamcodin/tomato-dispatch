"""Webhook signatures: X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>.

Refused, always with 401, because we cannot tell who sent it. Each case has an error code of its own:
  - a missing or malformed header                     MALFORMED_SIGNATURE
  - a signature that does not match                    INVALID_SIGNATURE   (forged or tampered body)
  - a timestamp more than 5 minutes from our clock     STALE_WEBHOOK       (replay of an old capture)
A copy that is fresh and well signed is for the service to judge: it knows which events it has seen.
The comparison is constant-time, and several v1= values are accepted (secret rotation).
"""

import hashlib
import hmac
import re
import time
from typing import Any

from app.core.errors import Unauthorized


def _refused(message: str, code: str, details: Any = None) -> Unauthorized:
    return Unauthorized(message, code=code, details=details, headers={"WWW-Authenticate": "X-Signature"})


def sign(secret: str, timestamp: int, raw_body: bytes) -> str:
    message = str(timestamp).encode() + b"." + raw_body
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def signature_header(secret: str, raw_body: bytes, timestamp: int | None = None) -> str:
    t = int(time.time()) if timestamp is None else timestamp
    return f"t={t},v1={sign(secret, t, raw_body)}"


def parse_header(header: str | None) -> tuple[int, list[str]]:
    if not header:
        raise _refused("Missing X-Signature header", "MALFORMED_SIGNATURE")
    timestamp: int | None = None
    signatures: list[str] = []
    for part in header.split(","):
        key, sep, value = part.strip().partition("=")
        if not sep:
            continue
        if key == "t":
            if not re.fullmatch(r"[0-9]{1,12}", value):
                raise _refused("Bad timestamp in X-Signature", "MALFORMED_SIGNATURE")
            timestamp = int(value)
        elif key == "v1" and value:
            signatures.append(value.strip().lower())
    if timestamp is None or not signatures:
        raise _refused("X-Signature must look like t=<unix seconds>,v1=<hex>", "MALFORMED_SIGNATURE")
    return timestamp, signatures


def verify(secret: str, header: str | None, raw_body: bytes, tolerance_seconds: int, now: float | None = None) -> int:
    """Return the signed timestamp if the request is authentic and fresh; raise otherwise."""
    timestamp, signatures = parse_header(header)
    expected = sign(secret, timestamp, raw_body).encode()
    if not any(hmac.compare_digest(expected, candidate.encode()) for candidate in signatures):  # bytes: any input is safe
        raise _refused("Webhook signature does not match", "INVALID_SIGNATURE")
    now = time.time() if now is None else now
    if abs(now - timestamp) > tolerance_seconds:
        age = {"tolerance_seconds": tolerance_seconds, "age_seconds": int(now - timestamp)}
        raise _refused("Webhook timestamp is outside the allowed window; possible replay", "STALE_WEBHOOK", age)
    return timestamp
