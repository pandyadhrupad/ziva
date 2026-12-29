"""Async Meta WhatsApp Cloud API v27.0 client with Pydantic validation and safety."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field, model_validator

from app.core.config import Settings, get_settings

logger = logging.getLogger(__name__)

# Recognized Meta WhatsApp Cloud API error codes
META_ERR_ACCOUNT_LOCKED = "131031"
META_ERR_PAYMENT_ELIGIBILITY = "131042"
META_ERR_SANDBOX_RECIPIENT = "131030"
META_ERR_REENGAGEMENT_REQUIRED = "131047"
META_ERR_TEMPLATE_PARAM = "132018"
META_ERR_CODE_190 = "190"

CREDENTIAL_STATE_HEALTHY = "healthy"
CREDENTIAL_STATE_DEGRADED = "degraded"

RECOGNIZED_META_ERRORS: dict[str, str] = {
    META_ERR_ACCOUNT_LOCKED: "Business Account locked (policy/verification/PIN) — outbound paused.",
    META_ERR_PAYMENT_ELIGIBILITY: (
        "Business eligibility payment issue (INR billing/GSTIN/e-mandate)."
    ),
    META_ERR_SANDBOX_RECIPIENT: "Recipient phone number not in sandbox allowed list.",
    META_ERR_REENGAGEMENT_REQUIRED: "Outside 24h customer service window — template required.",
    META_ERR_TEMPLATE_PARAM: "Template parameter validation failed (newlines/tabs/>4 spaces).",
    META_ERR_CODE_190: "Meta access token revoked or expired — tenant token health degraded.",
}

_MULTI_SPACE_RE = re.compile(r" {5,}")
_CTRL_WS_RE = re.compile(r"[\r\n\t]+")


def sanitize_template_param(text: str, *, max_len: int = 1024) -> str:
    """Sanitize a template body parameter to prevent Meta Error 132018.

    Meta forbids newlines, tabs, and more than 4 consecutive spaces in params.
    """
    cleaned = _CTRL_WS_RE.sub(" ", text)
    cleaned = _MULTI_SPACE_RE.sub("    ", cleaned).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1].rstrip() + "…"
    return cleaned or "-"


def build_recipient_fields(*, wa_id: str | None, bsuid: str | None) -> dict[str, str]:
    """Build Meta outbound addressing fields.

    Uses 'to' when wa_id is available; for BSUID-only contacts uses
    'recipient_type': 'individual' and 'recipient': '<bsuid>' (never 'to').
    """
    norm_wa = (wa_id or "").strip() or None
    norm_bsuid = (bsuid or "").strip() or None
    if norm_wa:
        return {"to": norm_wa}
    if norm_bsuid:
        return {"recipient_type": "individual", "recipient": norm_bsuid}
    raise ValueError("Cannot address Meta message without wa_id or bsuid.")


class ReplyButtonItem(BaseModel):
    id: str = Field(min_length=1, max_length=256)
    title: str = Field(min_length=1, max_length=20)


class ReplyButtonsMessage(BaseModel):
    body_text: str = Field(min_length=1, max_length=1024)
    buttons: list[ReplyButtonItem] = Field(min_length=1, max_length=3)
    footer_text: str | None = Field(default=None, max_length=60)


class ListRowItem(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    title: str = Field(min_length=1, max_length=24)
    description: str | None = Field(default=None, max_length=72)


class ListSectionItem(BaseModel):
    title: str = Field(min_length=1, max_length=24)
    rows: list[ListRowItem] = Field(min_length=1, max_length=10)


class ListMessagePayload(BaseModel):
    body_text: str = Field(min_length=1, max_length=1024)
    button_text: str = Field(min_length=1, max_length=20)
    sections: list[ListSectionItem] = Field(min_length=1, max_length=10)
    footer_text: str | None = Field(default=None, max_length=60)

    @model_validator(mode="after")
    def _validate_total_rows(self) -> ListMessagePayload:
        total = sum(len(s.rows) for s in self.sections)
        if total < 1 or total > 10:
            raise ValueError("Meta list messages must contain between 1 and 10 total rows.")
        return self


SendOutcome = Literal[
    "accepted",
    "retryable_error",
    "outcome_unknown",
    "auth_error",
    "permanent_error",
]


@dataclass(slots=True)
class MetaSendResult:
    outcome: SendOutcome
    wa_message_id: str | None = None
    media_id: str | None = None
    http_status: int | None = None
    error_code: str | None = None
    error_detail: str | None = None

    @property
    def accepted(self) -> bool:
        return self.outcome == "accepted"


class MetaCloudClient:
    """Stateless async client for Meta WhatsApp Cloud API."""

    def __init__(
        self,
        settings: Settings | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._external_client = http_client

    def messages_url(self, phone_number_id: str) -> str:
        base = self._settings.meta_graph_base_url
        ver = self._settings.meta_graph_api_version
        return f"{base}/{ver}/{phone_number_id}/messages"

    def media_url(self, phone_number_id: str) -> str:
        base = self._settings.meta_graph_base_url
        ver = self._settings.meta_graph_api_version
        return f"{base}/{ver}/{phone_number_id}/media"

    def _classify_http_error(
        self,
        response: httpx.Response,
        *,
        tenant_id: str | None = None,
    ) -> MetaSendResult:
        status = response.status_code
        error_code: str | None = None
        error_message = f"HTTP {status}"
        try:
            data = response.json()
            err = data.get("error") if isinstance(data, dict) else None
            if isinstance(err, dict):
                if err.get("code") is not None:
                    error_code = str(err["code"])
                msg = err.get("message") or err.get("error_user_msg") or ""
                if msg:
                    error_message = str(msg)[:300]
        except ValueError:
            pass

        if error_code in RECOGNIZED_META_ERRORS:
            logger.warning(
                "Meta API recognized error",
                extra={
                    "tenant_id": tenant_id,
                    "error_code": error_code,
                    "http_status": status,
                },
            )

        if status == 401 or error_code == META_ERR_CODE_190:
            result = MetaSendResult(
                outcome="auth_error",
                http_status=status,
                error_code=error_code or META_ERR_CODE_190,
                error_detail=error_message,
            )
        elif status in (429, 500, 502, 503, 504):
            result = MetaSendResult(
                outcome="retryable_error",
                http_status=status,
                error_code=error_code,
                error_detail=error_message,
            )
        else:
            result = MetaSendResult(
                outcome="permanent_error",
                http_status=status,
                error_code=error_code,
                error_detail=error_message,
            )

        logger.info(
            "Meta API error response classified",
            extra={
                "tenant_id": tenant_id,
                "outcome": result.outcome,
                "http_status": status,
                "error_code": result.error_code,
            },
        )
        return result

    async def _post_json(
        self,
        *,
        url: str,
        access_token: str,
        payload: dict[str, Any],
        tenant_id: str | None = None,
    ) -> MetaSendResult:
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        }
        timeout = httpx.Timeout(self._settings.meta_http_timeout_seconds)
        try:
            if self._external_client is not None:
                resp = await self._external_client.post(
                    url, headers=headers, json=payload, timeout=timeout
                )
            else:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    resp = await client.post(url, headers=headers, json=payload)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            # Definite pre-acceptance failure: safe to retry with backoff.
            logger.info(
                "Meta outbound connect failure (retryable)",
                extra={
                    "tenant_id": tenant_id,
                    "error_code": "connect_error",
                    "error_type": type(exc).__name__,
                },
            )
            return MetaSendResult(
                outcome="retryable_error",
                error_code="connect_error",
                error_detail=type(exc).__name__,
            )
        except (
            httpx.ReadTimeout,
            httpx.WriteTimeout,
            httpx.RemoteProtocolError,
            httpx.ReadError,
        ) as exc:
            # Bytes may already have reached Meta: NEVER blind-retry.
            logger.warning(
                "Meta outbound uncertain transport outcome (no blind retry)",
                extra={
                    "tenant_id": tenant_id,
                    "error_code": "uncertain_transport",
                    "error_type": type(exc).__name__,
                },
            )
            return MetaSendResult(
                outcome="outcome_unknown",
                error_code="uncertain_transport",
                error_detail=type(exc).__name__,
            )

        if 200 <= resp.status_code < 300:
            wa_msg_id: str | None = None
            try:
                data = resp.json()
                msgs = data.get("messages") if isinstance(data, dict) else None
                if isinstance(msgs, list) and msgs and isinstance(msgs[0], dict):
                    raw_id = msgs[0].get("id")
                    if raw_id:
                        wa_msg_id = str(raw_id)
            except ValueError:
                pass
            logger.info(
                "Meta outbound message accepted",
                extra={
                    "tenant_id": tenant_id,
                    "wa_message_id": wa_msg_id,
                    "http_status": resp.status_code,
                    "graph_version": self._settings.meta_graph_api_version,
                },
            )
            return MetaSendResult(
                outcome="accepted",
                wa_message_id=wa_msg_id,
                http_status=resp.status_code,
            )

        return self._classify_http_error(resp, tenant_id=tenant_id)

    async def send_text(
        self,
        *,
        phone_number_id: str,
        access_token: str,
        body: str,
        wa_id: str | None = None,
        bsuid: str | None = None,
        preview_url: bool = False,
        tenant_id: str | None = None,
    ) -> MetaSendResult:
        payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            **build_recipient_fields(wa_id=wa_id, bsuid=bsuid),
            "type": "text",
            "text": {"preview_url": preview_url, "body": body[:4096]},
        }
        return await self._post_json(
            url=self.messages_url(phone_number_id),
            access_token=access_token,
            payload=payload,
            tenant_id=tenant_id,
        )

    async def send_reply_buttons(
        self,
        *,
        phone_number_id: str,
        access_token: str,
        message: ReplyButtonsMessage,
        wa_id: str | None = None,
        bsuid: str | None = None,
        tenant_id: str | None = None,
    ) -> MetaSendResult:
        interactive: dict[str, Any] = {
            "type": "button",
            "body": {"text": message.body_text},
            "action": {
                "buttons": [
                    {"type": "reply", "reply": {"id": btn.id, "title": btn.title}}
                    for btn in message.buttons
                ]
            },
        }
        if message.footer_text:
            interactive["footer"] = {"text": message.footer_text}
        payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            **build_recipient_fields(wa_id=wa_id, bsuid=bsuid),
            "type": "interactive",
            "interactive": interactive,
        }
        return await self._post_json(
            url=self.messages_url(phone_number_id),
            access_token=access_token,
            payload=payload,
            tenant_id=tenant_id,
        )

    async def send_list_message(
        self,
        *,
        phone_number_id: str,
        access_token: str,
        message: ListMessagePayload,
        wa_id: str | None = None,
        bsuid: str | None = None,
        tenant_id: str | None = None,
    ) -> MetaSendResult:
        sections_payload: list[dict[str, Any]] = []
        for sec in message.sections:
            rows_payload: list[dict[str, Any]] = []
            for row in sec.rows:
                item: dict[str, Any] = {"id": row.id, "title": row.title}
                if row.description:
                    item["description"] = row.description
                rows_payload.append(item)
            sections_payload.append({"title": sec.title, "rows": rows_payload})

        interactive: dict[str, Any] = {
            "type": "list",
            "body": {"text": message.body_text},
            "action": {"button": message.button_text, "sections": sections_payload},
        }
        if message.footer_text:
            interactive["footer"] = {"text": message.footer_text}
        payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            **build_recipient_fields(wa_id=wa_id, bsuid=bsuid),
            "type": "interactive",
            "interactive": interactive,
        }
        return await self._post_json(
            url=self.messages_url(phone_number_id),
            access_token=access_token,
            payload=payload,
            tenant_id=tenant_id,
        )

    async def send_template(
        self,
        *,
        phone_number_id: str,
        access_token: str,
        template_name: str,
        language_code: str,
        body_params: list[str] | None = None,
        document_media_id: str | None = None,
        document_filename: str | None = None,
        wa_id: str | None = None,
        bsuid: str | None = None,
        tenant_id: str | None = None,
    ) -> MetaSendResult:
        components: list[dict[str, Any]] = []
        if document_media_id:
            doc_obj: dict[str, Any] = {"id": document_media_id}
            if document_filename:
                doc_obj["filename"] = document_filename
            components.append(
                {
                    "type": "header",
                    "parameters": [{"type": "document", "document": doc_obj}],
                }
            )
        if body_params:
            components.append(
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": sanitize_template_param(p)} for p in body_params
                    ],
                }
            )

        template_obj: dict[str, Any] = {
            "name": template_name,
            "language": {"code": language_code},
        }
        if components:
            template_obj["components"] = components

        payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            **build_recipient_fields(wa_id=wa_id, bsuid=bsuid),
            "type": "template",
            "template": template_obj,
        }
        return await self._post_json(
            url=self.messages_url(phone_number_id),
            access_token=access_token,
            payload=payload,
            tenant_id=tenant_id,
        )

    async def upload_media(
        self,
        *,
        phone_number_id: str,
        access_token: str,
        filename: str,
        content: bytes,
        mime_type: str = "application/pdf",
    ) -> MetaSendResult:
        headers = {"Authorization": f"Bearer {access_token}"}
        data = {"messaging_product": "whatsapp", "type": mime_type}
        files = {"file": (filename, content, mime_type)}
        timeout = httpx.Timeout(self._settings.meta_http_timeout_seconds)
        try:
            if self._external_client is not None:
                resp = await self._external_client.post(
                    self.media_url(phone_number_id),
                    headers=headers,
                    data=data,
                    files=files,
                    timeout=timeout,
                )
            else:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    resp = await client.post(
                        self.media_url(phone_number_id),
                        headers=headers,
                        data=data,
                        files=files,
                    )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            return MetaSendResult(
                outcome="retryable_error",
                error_code="connect_error",
                error_detail=type(exc).__name__,
            )
        except (
            httpx.ReadTimeout,
            httpx.WriteTimeout,
            httpx.RemoteProtocolError,
            httpx.ReadError,
        ) as exc:
            return MetaSendResult(
                outcome="outcome_unknown",
                error_code="uncertain_transport",
                error_detail=type(exc).__name__,
            )

        if 200 <= resp.status_code < 300:
            try:
                body = resp.json()
                media_id = str(body["id"]) if isinstance(body, dict) and body.get("id") else None
            except ValueError:
                media_id = None
            return MetaSendResult(
                outcome="accepted",
                media_id=media_id,
                http_status=resp.status_code,
            )
        return self._classify_http_error(resp)

    async def send_document(
        self,
        *,
        phone_number_id: str,
        access_token: str,
        media_id: str,
        filename: str,
        caption: str | None = None,
        wa_id: str | None = None,
        bsuid: str | None = None,
        tenant_id: str | None = None,
    ) -> MetaSendResult:
        doc_obj: dict[str, Any] = {"id": media_id, "filename": filename}
        if caption:
            doc_obj["caption"] = caption[:1024]
        payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            **build_recipient_fields(wa_id=wa_id, bsuid=bsuid),
            "type": "document",
            "document": doc_obj,
        }
        return await self._post_json(
            url=self.messages_url(phone_number_id),
            access_token=access_token,
            payload=payload,
            tenant_id=tenant_id,
        )
