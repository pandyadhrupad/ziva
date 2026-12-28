"""Application exception hierarchy and safe JSON error response handlers."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.core.logging import request_id_var

logger = logging.getLogger(__name__)


class ZivaError(Exception):
    """Base error with safe machine code and HTTP status."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "internal_error",
        status_code: int = 500,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code


class CredentialUnavailableError(ZivaError):
    """Raised when a tenant lacks usable encrypted credentials (fail closed)."""

    def __init__(self, message: str = "Tenant credentials are unavailable.") -> None:
        super().__init__(message, code="credential_unavailable", status_code=503)


class PolicyBlockedError(ZivaError):
    """Raised when outbound policy blocks a send (24h window, opt-out, lock)."""

    def __init__(self, message: str, *, code: str = "outbound_policy_blocked") -> None:
        super().__init__(message, code=code, status_code=403)


class SSRFBlockedError(ZivaError):
    """Raised when an outbound URL fails SSRF safety checks."""

    def __init__(self, message: str = "Webhook URL blocked by SSRF policy.") -> None:
        super().__init__(message, code="ssrf_blocked", status_code=400)


def error_envelope(code: str, message: str, request_id: str | None = None) -> dict[str, Any]:
    return {
        "error": {
            "code": code,
            "message": message,
            "request_id": request_id or request_id_var.get(),
        }
    }


def register_exception_handlers(app: FastAPI) -> None:
    """Attach handlers guaranteeing no tracebacks, SQL, or secrets leak in responses."""

    @app.exception_handler(ZivaError)
    async def _ziva_error_handler(_request: Request, exc: ZivaError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=error_envelope(exc.code, exc.message),
        )

    @app.exception_handler(HTTPException)
    async def _http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
        detail = exc.detail if isinstance(exc.detail, str) else "Request failed."
        code = f"http_{exc.status_code}"
        return JSONResponse(
            status_code=exc.status_code,
            content=error_envelope(code, detail),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error_handler(
        _request: Request, _exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content=error_envelope("validation_error", "Invalid request payload or parameters."),
        )

    @app.exception_handler(Exception)
    async def _unhandled_exception_handler(_request: Request, _exc: Exception) -> JSONResponse:
        logger.exception("Unhandled server exception")
        return JSONResponse(
            status_code=500,
            content=error_envelope("internal_error", "An internal error occurred."),
        )
