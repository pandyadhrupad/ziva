"""Meta WhatsApp Cloud API inbound webhook parser (2026 BSUID/username ready)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.core.datetime_utils import parse_unix_timestamp

logger = logging.getLogger(__name__)

UNSUPPORTED_MEDIA_TYPES = frozenset(
    {
        "audio",
        "image",
        "document",
        "video",
        "sticker",
        "location",
        "reaction",
        "contacts",
        "unsupported",
    }
)


def clean_str(value: Any) -> str | None:
    """Normalize empty/whitespace strings to None."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


@dataclass(slots=True)
class ParsedInboundMessage:
    phone_number_id: str
    wa_message_id: str
    timestamp: datetime | None
    msg_type: str
    wa_id: str | None = None
    bsuid: str | None = None
    parent_user_id: str | None = None
    username: str | None = None
    profile_name: str | None = None
    text_body: str | None = None
    interactive_id: str | None = None
    interactive_title: str | None = None
    media_id: str | None = None
    is_unsupported: bool = False
    raw_message: dict[str, Any] = field(default_factory=dict)

    @property
    def effective_text(self) -> str:
        if self.text_body:
            return self.text_body
        if self.interactive_title:
            return self.interactive_title
        if self.interactive_id:
            return self.interactive_id
        return ""


@dataclass(slots=True)
class ParsedStatusUpdate:
    phone_number_id: str
    wa_message_id: str
    status: str
    status_timestamp: datetime | None
    recipient_id: str | None = None
    recipient_user_id: str | None = None
    error_code: str | None = None
    error_detail: str | None = None


@dataclass(slots=True)
class ParsedWebhookBatch:
    messages: list[ParsedInboundMessage] = field(default_factory=list)
    statuses: list[ParsedStatusUpdate] = field(default_factory=list)
    ignored_fields: list[str] = field(default_factory=list)


def _index_contacts(
    raw_contacts: list[Any],
) -> tuple[dict[str, dict[str, str | None]], dict[str, dict[str, str | None]]]:
    by_wa_id: dict[str, dict[str, str | None]] = {}
    by_bsuid: dict[str, dict[str, str | None]] = {}
    for raw in raw_contacts:
        if not isinstance(raw, dict):
            continue
        wa_id = clean_str(raw.get("wa_id"))
        bsuid = clean_str(raw.get("user_id"))
        parent_user_id = clean_str(raw.get("parent_user_id"))
        profile_val = raw.get("profile")
        profile: dict[str, Any] = profile_val if isinstance(profile_val, dict) else {}
        info: dict[str, str | None] = {
            "wa_id": wa_id,
            "bsuid": bsuid,
            "parent_user_id": parent_user_id,
            "username": clean_str(profile.get("username")),
            "profile_name": clean_str(profile.get("name")),
        }
        if wa_id:
            by_wa_id[wa_id] = info
        if bsuid:
            by_bsuid[bsuid] = info
    return by_wa_id, by_bsuid


def parse_meta_webhook_payload(payload: dict[str, Any]) -> ParsedWebhookBatch:
    """Extract normalized inbound messages and delivery statuses from a Meta webhook."""
    batch = ParsedWebhookBatch()
    if payload.get("object") != "whatsapp_business_account":
        return batch

    raw_entries = payload.get("entry")
    entries: list[Any] = raw_entries if isinstance(raw_entries, list) else []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        raw_changes = entry.get("changes")
        changes: list[Any] = raw_changes if isinstance(raw_changes, list) else []
        for change in changes:
            if not isinstance(change, dict):
                continue
            field_name = clean_str(change.get("field")) or "unknown"
            if field_name != "messages":
                batch.ignored_fields.append(field_name)
                if field_name in ("account_update", "message_template_status_update"):
                    logger.warning(
                        "Ignoring unhandled Meta webhook field",
                        extra={"webhook_field": field_name},
                    )
                continue

            value = change.get("value")
            if not isinstance(value, dict):
                continue
            metadata_val = value.get("metadata")
            metadata: dict[str, Any] = metadata_val if isinstance(metadata_val, dict) else {}
            phone_number_id = clean_str(metadata.get("phone_number_id"))
            if not phone_number_id:
                continue

            raw_contacts_val = value.get("contacts")
            raw_contacts: list[Any] = raw_contacts_val if isinstance(raw_contacts_val, list) else []
            contacts_by_wa, contacts_by_bsuid = _index_contacts(raw_contacts)

            raw_messages_val = value.get("messages")
            raw_messages: list[Any] = raw_messages_val if isinstance(raw_messages_val, list) else []
            for msg in raw_messages:
                if not isinstance(msg, dict):
                    continue
                wa_msg_id = clean_str(msg.get("id"))
                if not wa_msg_id:
                    continue

                msg_wa_id = clean_str(msg.get("from"))
                msg_bsuid = clean_str(msg.get("from_user_id"))
                msg_parent = clean_str(msg.get("from_parent_user_id"))

                # Match contact strictly by reliable ID (wa_id or bsuid), never profile_name.
                matched: dict[str, str | None] = {}
                if msg_wa_id and msg_wa_id in contacts_by_wa:
                    matched = contacts_by_wa[msg_wa_id]
                elif msg_bsuid and msg_bsuid in contacts_by_bsuid:
                    matched = contacts_by_bsuid[msg_bsuid]

                wa_id = msg_wa_id or matched.get("wa_id")
                bsuid = msg_bsuid or matched.get("bsuid")
                parent_user_id = msg_parent or matched.get("parent_user_id")
                username = matched.get("username")
                profile_name = matched.get("profile_name")

                if not wa_id and not bsuid:
                    continue

                msg_type = clean_str(msg.get("type")) or "unsupported"
                parsed = ParsedInboundMessage(
                    phone_number_id=phone_number_id,
                    wa_message_id=wa_msg_id,
                    timestamp=parse_unix_timestamp(msg.get("timestamp")),
                    msg_type=msg_type,
                    wa_id=wa_id,
                    bsuid=bsuid,
                    parent_user_id=parent_user_id,
                    username=username,
                    profile_name=profile_name,
                    raw_message=msg,
                )

                if msg_type == "text":
                    text_val = msg.get("text")
                    text_obj: dict[str, Any] = text_val if isinstance(text_val, dict) else {}
                    parsed.text_body = clean_str(text_obj.get("body"))
                elif msg_type == "interactive":
                    inter_val = msg.get("interactive")
                    inter: dict[str, Any] = inter_val if isinstance(inter_val, dict) else {}
                    inter_type = clean_str(inter.get("type"))
                    btn_reply = inter.get("button_reply")
                    lst_reply = inter.get("list_reply")
                    if inter_type == "button_reply" and isinstance(btn_reply, dict):
                        parsed.interactive_id = clean_str(btn_reply.get("id"))
                        parsed.interactive_title = clean_str(btn_reply.get("title"))
                    elif inter_type == "list_reply" and isinstance(lst_reply, dict):
                        parsed.interactive_id = clean_str(lst_reply.get("id"))
                        parsed.interactive_title = clean_str(lst_reply.get("title"))
                    else:
                        parsed.is_unsupported = True
                elif msg_type == "button":
                    btn_val = msg.get("button")
                    btn: dict[str, Any] = btn_val if isinstance(btn_val, dict) else {}
                    parsed.interactive_id = clean_str(btn.get("payload"))
                    parsed.interactive_title = clean_str(btn.get("text"))
                else:
                    parsed.is_unsupported = True
                    media_obj = msg.get(msg_type)
                    if isinstance(media_obj, dict):
                        parsed.media_id = clean_str(media_obj.get("id"))

                batch.messages.append(parsed)

            raw_statuses_val = value.get("statuses")
            raw_statuses: list[Any] = raw_statuses_val if isinstance(raw_statuses_val, list) else []
            for st in raw_statuses:
                if not isinstance(st, dict):
                    continue
                wa_msg_id = clean_str(st.get("id"))
                status_str = clean_str(st.get("status"))
                if not wa_msg_id or not status_str:
                    continue

                err_code: str | None = None
                err_detail: str | None = None
                errors = st.get("errors")
                if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                    e0 = errors[0]
                    if e0.get("code") is not None:
                        err_code = str(e0["code"])
                    err_detail = clean_str(e0.get("message")) or clean_str(e0.get("title"))

                batch.statuses.append(
                    ParsedStatusUpdate(
                        phone_number_id=phone_number_id,
                        wa_message_id=wa_msg_id,
                        status=status_str.lower(),
                        status_timestamp=parse_unix_timestamp(st.get("timestamp")),
                        recipient_id=clean_str(st.get("recipient_id")),
                        recipient_user_id=clean_str(st.get("recipient_user_id")),
                        error_code=err_code,
                        error_detail=err_detail,
                    )
                )

    return batch
