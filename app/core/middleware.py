"""What happens around every request: an id, a log line, a size limit, and a clean answer if something crashes."""

import logging
import re
import time
import uuid

from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core import metrics
from app.core.config import settings
from app.core.errors import error_body
from app.core.logging import request_id_var

log = logging.getLogger("tomato.request")

SAFE_ID = re.compile(r"[A-Za-z0-9._:-]{1,100}")
SLOW_MS = 1000
# Called every few seconds by every rider: only logged when slow or failing.
FREQUENT = ("/location", "/offers", "/healthz", "/readyz")
STREAMS = ("/track", "/stream")


class RequestContextMiddleware:
    """Gives every request an id (or keeps a well-formed X-Request-ID), returns it, and puts it on every log
    line written while handling it. A crash becomes the standard 500 body with that same id."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        if settings.client_ip_header and headers.get("x-forwarded-proto") == "https":
            scope["scheme"] = "https"  # the host's edge ended the TLS connection; redirects must stay on https
        incoming = headers.get("x-request-id", "")
        request_id = incoming if SAFE_ID.fullmatch(incoming) else uuid.uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        token = request_id_var.set(request_id)
        started, status = time.perf_counter(), 0

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message = {**message, "headers": [*message.get("headers", []), (b"x-request-id", request_id.encode())]}
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except Exception:
            log.exception("unhandled error on %s %s", scope["method"], scope["path"])
            if status:  # the answer had already started: the server has to cut the connection
                raise
            body = error_body("INTERNAL_ERROR", "Something went wrong on our side", None, request_id)
            await JSONResponse(body, status_code=500)(scope, receive, send_with_id)
        finally:
            ms = (time.perf_counter() - started) * 1000
            # No answer at all: the caller hung up first. nginx calls that 499.
            metrics.observe(scope["method"], self._route(scope), status or 499, ms, stream=scope["path"].endswith(STREAMS))
            self._log(scope, status, ms)
            request_id_var.reset(token)

    @staticmethod
    def _route(scope: Scope) -> str:
        return getattr(scope.get("route"), "path", None) or "(none)"  # strangers' made-up addresses all count as one

    @staticmethod
    def _log(scope: Scope, status: int, ms: float) -> None:
        path = scope["path"]  # never the query string: it can carry a token
        slow = ms > SLOW_MS and not path.endswith(STREAMS)
        if status < 500 and not slow and path.endswith(FREQUENT):
            return
        level = logging.WARNING if status >= 500 or slow else logging.INFO
        log.log(level, "request", extra={"data": {"method": scope["method"], "path": path, "status": status, "ms": round(ms, 1)}})


class BodyLimitMiddleware:
    """Refuses oversized bodies instead of reading them into memory."""

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        too_large = f"The body may be at most {self.max_bytes} bytes"
        declared = Headers(scope=scope).get("content-length", "")
        if declared.isdigit() and int(declared) > self.max_bytes:
            body = error_body("PAYLOAD_TOO_LARGE", too_large, None, scope.get("state", {}).get("request_id"))
            await JSONResponse(body, status_code=413)(scope, receive, send)
            return
        received = 0

        async def counted() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:  # sent without a Content-Length
                    raise HTTPException(413, too_large)
            return message

        await self.app(scope, counted, send)
