"""One error format for every failure:

    {"error": {"code": "INVALID_TRANSITION", "message": "...", "details": {...}, "request_id": "..."}}
"""

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from sqlalchemy.exc import DataError, InterfaceError, InternalError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from starlette.exceptions import HTTPException as StarletteHTTPException

log = logging.getLogger("tomato.errors")


class AppError(Exception):
    status_code = 400
    code = "BAD_REQUEST"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status_code: int | None = None,
        details: Any = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        if status_code:
            self.status_code = status_code
        self.details = details
        self.headers = headers


class BadRequest(AppError):
    status_code = 400
    code = "BAD_REQUEST"


class Unauthorized(AppError):
    status_code = 401
    code = "UNAUTHORIZED"

    def __init__(self, message: str = "Authentication required", **kw: Any) -> None:
        kw.setdefault("headers", {"WWW-Authenticate": "Bearer"})
        super().__init__(message, **kw)


class Forbidden(AppError):
    status_code = 403
    code = "FORBIDDEN"


class NotFound(AppError):
    status_code = 404
    code = "NOT_FOUND"


class Conflict(AppError):
    status_code = 409
    code = "CONFLICT"


class Unprocessable(AppError):
    status_code = 422
    code = "VALIDATION_ERROR"


class TooManyRequests(AppError):
    status_code = 429
    code = "RATE_LIMITED"


class Unavailable(AppError):
    status_code = 503
    code = "TEMPORARILY_UNAVAILABLE"

    def __init__(self, message: str = "We are a bit busy, please try again in a moment", **kw: Any) -> None:
        kw.setdefault("headers", {"Retry-After": "2"})
        super().__init__(message, **kw)


def error_body(code: str, message: str, details: Any = None, request_id: str | None = None) -> dict:
    body: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        body["details"] = details
    if request_id:
        body["request_id"] = request_id
    return {"error": body}


def _request_id(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


_HTTP_CODES = {
    400: "BAD_REQUEST",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    413: "PAYLOAD_TOO_LARGE",
    415: "UNSUPPORTED_MEDIA_TYPE",
    422: "VALIDATION_ERROR",
    429: "RATE_LIMITED",
    503: "TEMPORARILY_UNAVAILABLE",
}


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(request: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            error_body(exc.code, exc.message, exc.details, _request_id(request)),
            status_code=exc.status_code,
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        details = []
        for err in exc.errors():
            loc = [str(part) for part in err.get("loc", ())]
            if loc and loc[0] in ("body", "query", "path", "header"):
                loc = loc[1:]
            details.append({"field": ".".join(loc) or None, "message": err.get("msg"), "type": err.get("type")})
        return JSONResponse(
            error_body("VALIDATION_ERROR", "Request validation failed", details, _request_id(request)),
            status_code=422,
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = _HTTP_CODES.get(exc.status_code, "HTTP_ERROR")
        message = exc.detail if isinstance(exc.detail, str) else code.replace("_", " ").capitalize()
        return JSONResponse(
            error_body(code, message, None, _request_id(request)),
            status_code=exc.status_code,
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(DataError)
    async def _unstorable(request: Request, exc: DataError) -> JSONResponse:
        """A value passed validation but Postgres cannot hold it: still the caller's mistake, not a crash."""
        log.warning("value rejected by the database on %s: %s", request.url.path, exc.orig)
        body = error_body("VALIDATION_ERROR", "A value in the request cannot be stored", None, _request_id(request))
        return JSONResponse(body, status_code=422)

    async def _unavailable(request: Request, exc: Exception) -> JSONResponse:
        """Postgres or Redis is away, or every connection is in use: ask the caller to retry."""
        log.error("dependency unavailable on %s %s: %s: %s", request.method, request.url.path, type(exc).__name__, exc)
        busy = Unavailable()
        return JSONResponse(error_body(busy.code, busy.message, None, _request_id(request)), status_code=503, headers=busy.headers)

    # InternalError: the connection broke in the middle of a statement, and cleaning up after it failed as well.
    for kind in (OperationalError, InterfaceError, InternalError, PoolTimeout, RedisError, OSError):
        app.add_exception_handler(kind, _unavailable)
