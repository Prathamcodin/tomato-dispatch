"""Webhook signatures: X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>.

Rejected (all 400, each with its own error code):
  - a missing or malformed header                     MALFORMED_SIGNATURE
  - a signature that does not match                    INVALID_SIGNATURE   (forged or tampered body)
  - a timestamp more than 5 minutes from our clock     STALE_WEBHOOK       (replay of an old capture)
The comparison is constant-time, and several v1= values are accepted (secret rotation).
"""

import hashlib
import hmac
import re
import time

from app.core.errors import BadRequest


def sign(secret: str, timestamp: int, raw_body: bytes) -> str:
    message = str(timestamp).encode() + b"." + raw_body
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def signature_header(secret: str, raw_body: bytes, timestamp: int | None = None) -> str:
    t = int(time.time()) if timestamp is None else timestamp
    return f"t={t},v1={sign(secret, t, raw_body)}"


def parse_header(header: str | None) -> tuple[int, list[str]]:
    if not header:
        raise BadRequest("Missing X-Signature header", code="MALFORMED_SIGNATURE")
    timestamp: int | None = None
    signatures: list[str] = []
    for part in header.split(","):
        key, sep, value = part.strip().partition("=")
        if not sep:
            continue
        if key == "t":
            if not re.fullmatch(r"[0-9]{1,12}", value):
                raise BadRequest("Bad timestamp in X-Signature", code="MALFORMED_SIGNATURE")
            timestamp = int(value)
        elif key == "v1" and value:
            signatures.append(value.strip().lower())
    if timestamp is None or not signatures:
        raise BadRequest("X-Signature must look like t=<unix seconds>,v1=<hex>", code="MALFORMED_SIGNATURE")
    return timestamp, signatures


def verify(secret: str, header: str | None, raw_body: bytes, tolerance_seconds: int, now: float | None = None) -> int:
    """Return the signed timestamp if the request is authentic and fresh; raise otherwise."""
    timestamp, signatures = parse_header(header)
    expected = sign(secret, timestamp, raw_body).encode()
    if not any(hmac.compare_digest(expected, candidate.encode()) for candidate in signatures):  # bytes: any input is safe
        raise BadRequest("Webhook signature does not match", code="INVALID_SIGNATURE")
    now = time.time() if now is None else now
    if abs(now - timestamp) > tolerance_seconds:
        raise BadRequest(
            "Webhook timestamp is outside the allowed window; possible replay",
            code="STALE_WEBHOOK",
            details={"tolerance_seconds": tolerance_seconds, "age_seconds": int(now - timestamp)},
        )
    return timestamp
