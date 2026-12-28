"""Commerce & payment webhook signature verifiers (Razorpay, Shopify, Stripe, Custom)."""

from __future__ import annotations

import hmac
import json
import time
from dataclasses import dataclass
from typing import Any

from app.core.crypto import verify_hmac_sha256_base64, verify_hmac_sha256_hex


@dataclass(slots=True)
class VerifiedFlowEvent:
    external_event_id: str
    event_type: str
    payload: dict[str, Any]


class FlowWebhookError(Exception):
    def __init__(self, message: str, *, status_code: int) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _parse_json_dict(raw_body: bytes) -> dict[str, Any]:
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FlowWebhookError("Invalid JSON webhook body.", status_code=400) from exc
    if not isinstance(parsed, dict):
        raise FlowWebhookError("Webhook JSON payload must be an object.", status_code=400)
    return parsed


def verify_razorpay_webhook(
    *,
    raw_body: bytes,
    headers: dict[str, str],
    secret: str,
) -> VerifiedFlowEvent:
    """Verify Razorpay X-Razorpay-Signature (HMAC-SHA256 hex) + required event ID header."""
    event_id = (headers.get("x-razorpay-event-id") or "").strip()
    if not event_id:
        raise FlowWebhookError("Missing required X-Razorpay-Event-Id header.", status_code=400)

    sig = (headers.get("x-razorpay-signature") or "").strip()
    if not verify_hmac_sha256_hex(secret, raw_body, sig):
        raise FlowWebhookError("Invalid Razorpay webhook signature.", status_code=403)

    payload = _parse_json_dict(raw_body)
    event_type = str(payload.get("event") or "razorpay.event")
    return VerifiedFlowEvent(external_event_id=event_id, event_type=event_type, payload=payload)


def verify_shopify_webhook(
    *,
    raw_body: bytes,
    headers: dict[str, str],
    secret: str,
) -> VerifiedFlowEvent:
    """Verify Shopify X-Shopify-Hmac-Sha256 (base64 HMAC) + required webhook ID header."""
    event_id = (headers.get("x-shopify-webhook-id") or "").strip()
    if not event_id:
        raise FlowWebhookError("Missing required X-Shopify-Webhook-Id header.", status_code=400)

    sig = (headers.get("x-shopify-hmac-sha256") or "").strip()
    if not verify_hmac_sha256_base64(secret, raw_body, sig):
        raise FlowWebhookError("Invalid Shopify webhook signature.", status_code=403)

    payload = _parse_json_dict(raw_body)
    topic = (headers.get("x-shopify-topic") or "").strip() or "shopify.event"
    return VerifiedFlowEvent(external_event_id=event_id, event_type=topic, payload=payload)


def verify_stripe_webhook(
    *,
    raw_body: bytes,
    headers: dict[str, str],
    secret: str,
    tolerance_seconds: int = 300,
    now_unix: float | None = None,
) -> VerifiedFlowEvent:
    """Verify Stripe-Signature supporting secret rotation (ALL v1= values) & replay window."""
    sig_header = (headers.get("stripe-signature") or "").strip()
    if not sig_header:
        raise FlowWebhookError("Missing Stripe-Signature header.", status_code=403)

    timestamp_str: str | None = None
    v1_signatures: list[str] = []
    for part in sig_header.split(","):
        kv = part.strip().split("=", 1)
        if len(kv) != 2:
            continue
        key, val = kv[0].strip(), kv[1].strip()
        if key == "t":
            timestamp_str = val
        elif key == "v1" and val:
            v1_signatures.append(val.lower())

    if not timestamp_str or not v1_signatures:
        raise FlowWebhookError("Malformed Stripe-Signature header.", status_code=403)

    try:
        ts_val = int(timestamp_str)
    except ValueError:
        raise FlowWebhookError("Invalid Stripe signature timestamp.", status_code=403) from None

    now = time.time() if now_unix is None else now_unix
    if abs(now - ts_val) > tolerance_seconds:
        raise FlowWebhookError(
            "Stripe webhook timestamp outside replay tolerance.", status_code=403
        )

    signed_payload = f"{timestamp_str}.".encode() + raw_body
    # Check against ALL v1= signatures to support zero-downtime Stripe secret rotation.
    matched = False
    for candidate in v1_signatures:
        if verify_hmac_sha256_hex(secret, signed_payload, candidate):
            matched = True
            # Intentionally avoid short-circuiting comparisons across rotation candidates
    if not matched:
        raise FlowWebhookError("Invalid Stripe webhook signature.", status_code=403)

    payload = _parse_json_dict(raw_body)
    event_id = str(payload.get("id") or "").strip()
    if not event_id:
        raise FlowWebhookError("Missing Stripe event.id in payload.", status_code=400)
    event_type = str(payload.get("type") or "stripe.event")
    return VerifiedFlowEvent(external_event_id=event_id, event_type=event_type, payload=payload)


def verify_custom_webhook(
    *,
    raw_body: bytes,
    headers: dict[str, str],
    secret: str,
    tolerance_seconds: int = 300,
    now_unix: float | None = None,
) -> VerifiedFlowEvent:
    """Verify Custom X-Ziva-Signature (HMAC-SHA256 hex) with optional timestamp tolerance."""
    sig = (headers.get("x-ziva-signature") or "").strip()
    if not sig:
        raise FlowWebhookError("Missing X-Ziva-Signature header.", status_code=403)
    if sig.startswith("sha256="):
        sig = sig[7:]

    ts_header = (headers.get("x-ziva-timestamp") or "").strip()
    if ts_header:
        try:
            ts_val = int(ts_header)
        except ValueError:
            raise FlowWebhookError("Invalid X-Ziva-Timestamp header.", status_code=403) from None
        now = time.time() if now_unix is None else now_unix
        if abs(now - ts_val) > tolerance_seconds:
            raise FlowWebhookError(
                "Custom webhook timestamp outside replay tolerance.", status_code=403
            )
        signed_bytes = f"{ts_header}.".encode() + raw_body
        if not verify_hmac_sha256_hex(secret, signed_bytes, sig):
            raise FlowWebhookError("Invalid custom webhook signature.", status_code=403)
    else:
        if not verify_hmac_sha256_hex(secret, raw_body, sig):
            raise FlowWebhookError("Invalid custom webhook signature.", status_code=403)

    payload = _parse_json_dict(raw_body)
    event_id = (headers.get("x-ziva-event-id") or "").strip() or str(
        payload.get("event_id") or ""
    ).strip()
    if not event_id:
        raise FlowWebhookError(
            "Missing event ID (X-Ziva-Event-Id header or event_id body field).",
            status_code=400,
        )
    event_type = str(payload.get("event_type") or "custom.event")
    return VerifiedFlowEvent(external_event_id=event_id, event_type=event_type, payload=payload)


def verify_flow_webhook(
    *,
    source: str,
    raw_body: bytes,
    headers: dict[str, str],
    secret: str,
    stripe_tolerance_seconds: int = 300,
    custom_tolerance_seconds: int = 300,
) -> VerifiedFlowEvent:
    """Dispatch verification to the provider-specific raw-body verifier."""
    norm_headers = {k.lower(): v for k, v in headers.items()}
    if source == "razorpay":
        return verify_razorpay_webhook(raw_body=raw_body, headers=norm_headers, secret=secret)
    if source == "shopify":
        return verify_shopify_webhook(raw_body=raw_body, headers=norm_headers, secret=secret)
    if source == "stripe":
        return verify_stripe_webhook(
            raw_body=raw_body,
            headers=norm_headers,
            secret=secret,
            tolerance_seconds=stripe_tolerance_seconds,
        )
    if source == "custom":
        return verify_custom_webhook(
            raw_body=raw_body,
            headers=norm_headers,
            secret=secret,
            tolerance_seconds=custom_tolerance_seconds,
        )
    # Use hmac.compare_digest dummy reference? Not needed; reject unknown source cleanly.
    _ = hmac
    raise FlowWebhookError("Unsupported Flow webhook source.", status_code=404)
