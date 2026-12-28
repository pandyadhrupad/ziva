"""Structured JSON logging with strict secret and PII redaction."""

from __future__ import annotations

import json
import logging
import re
import sys
from contextvars import ContextVar
from typing import Any

from app.core.datetime_utils import utc_now

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")
correlation_id_var: ContextVar[str] = ContextVar("correlation_id", default="-")

_REDACTED = "[REDACTED]"

_SENSITIVE_KEYS = frozenset(
    {
        "access_token",
        "access_token_encrypted",
        "api_key",
        "admin_api_key",
        "authorization",
        "x-api-key",
        "x-hub-signature-256",
        "x-razorpay-signature",
        "x-shopify-hmac-sha256",
        "stripe-signature",
        "x-ziva-signature",
        "meta_app_secret",
        "meta_verify_token",
        "token_encryption_keys",
        "webhook_secret",
        "secret",
        "password",
        "smtp_password",
        "resend_api_key",
        "llm_api_key",
        "google_sheets_access_token",
        "google_sheets_service_account_json",
        "razorpay_webhook_secret",
        "shopify_webhook_secret",
        "stripe_webhook_secret",
        "custom_webhook_secret",
        "raw_key",
        "wa_id",
        "phone",
        "bsuid",
        "from",
        "to",
        "recipient",
        "recipient_id",
        "recipient_user_id",
        "from_user_id",
        "staff_notify_whatsapp",
        "staff_notify_bsuid",
        "staff_notify_email",
        "buyer_address",
        "email",
    }
)

_SECRET_VALUE_PATTERNS = (
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*"),
    re.compile(r"\bEAA[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9\-_]{16,}\b"),
    re.compile(r"\bgAAAAA[A-Za-z0-9\-_=]{20,}\b"),
    re.compile(r"\b(?:\+?\d{10,15})\b"),
    re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"),
)


def mask_identifier(value: str | None) -> str:
    """Return a non-PII masked preview of a phone number, BSUID, or key."""
    if not value:
        return "-"
    cleaned = value.strip()
    if len(cleaned) <= 4:
        return "****"
    return f"***{cleaned[-4:]}"


def redact_string(value: str) -> str:
    """Scrub secret tokens, emails, and full phone numbers from a log string."""
    result = value
    for pattern in _SECRET_VALUE_PATTERNS:
        result = pattern.sub(_REDACTED, result)
    return result


def redact_data(obj: Any, *, _depth: int = 0) -> Any:
    """Recursively redact sensitive dict keys and token/PII patterns."""
    if _depth > 8:
        return "[TRUNCATED]"
    if isinstance(obj, dict):
        sanitized: dict[str, Any] = {}
        for k, v in obj.items():
            key_lower = str(k).lower()
            if (
                key_lower in _SENSITIVE_KEYS
                or key_lower.endswith("_encrypted")
                or key_lower.endswith("_secret")
                or key_lower.endswith("_token")
            ):
                sanitized[str(k)] = _REDACTED
            else:
                sanitized[str(k)] = redact_data(v, _depth=_depth + 1)
        return sanitized
    if isinstance(obj, (list, tuple)):
        return [redact_data(item, _depth=_depth + 1) for item in obj]
    if isinstance(obj, str):
        return redact_string(obj)
    return obj


class JsonLogFormatter(logging.Formatter):
    """Formats log records as single-line redacted JSON."""

    _STANDARD_ATTRS = frozenset(
        {
            "args",
            "asctime",
            "created",
            "exc_info",
            "exc_text",
            "filename",
            "funcName",
            "levelname",
            "levelno",
            "lineno",
            "module",
            "msecs",
            "message",
            "msg",
            "name",
            "pathname",
            "process",
            "processName",
            "relativeCreated",
            "stack_info",
            "thread",
            "threadName",
            "taskName",
        }
    )

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": utc_now().isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_string(record.getMessage()),
            "request_id": request_id_var.get(),
            "correlation_id": correlation_id_var.get(),
        }
        extra = {
            k: v
            for k, v in record.__dict__.items()
            if k not in self._STANDARD_ATTRS and not k.startswith("_")
        }
        if extra:
            payload["context"] = redact_data(extra)
        if record.exc_info:
            payload["exception"] = redact_string(self.formatException(record.exc_info))
        return json.dumps(payload, default=str, ensure_ascii=False)


def configure_logging(level: str = "INFO") -> None:
    """Configure root logger for structured JSON output with redaction."""
    root = logging.getLogger()
    root.setLevel(level.upper())
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonLogFormatter())
    root.handlers.clear()
    root.addHandler(handler)
    # Prevent verbose third-party loggers from printing raw HTTP URLs/headers
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
