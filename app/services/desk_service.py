"""Ziva Desk deterministic state machine (menus, FAQs, lead capture — ₹0 LLM cost)."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.meta_client import (
    ListMessagePayload,
    ListRowItem,
    ListSectionItem,
    ReplyButtonItem,
    ReplyButtonsMessage,
)
from app.db.models import Contact, Conversation, Lead, OutboxEvent, Tenant
from app.services.inbound_parser import ParsedInboundMessage
from app.services.outbound_policy import enqueue_outbound_message

_GUJARATI_RE = re.compile(r"[\u0A80-\u0AFF]")
_HINGLISH_WORDS = frozenset(
    {
        "kya",
        "kitna",
        "kitne",
        "btao",
        "batao",
        "chahiye",
        "hai",
        "hain",
        "ka",
        "ki",
        "ke",
        "bhav",
        "kimat",
        "madad",
        "namaste",
        "bhai",
        "karo",
        "kare",
        "kaise",
        "kaha",
        "bhejo",
        "dekhna",
        "paisa",
    }
)
_GREETINGS = frozenset(
    {
        "hi",
        "hello",
        "hey",
        "menu",
        "home",
        "start",
        "namaste",
        "namaskar",
        "help",
        "options",
        "કેમ છો",
        "મેનુ",
        "નમસ્તે",
    }
)


def detect_language(text: str | None, fallback: str | None = None) -> str:
    """Deterministically detect EN, Hinglish, or Gujarati."""
    if text:
        if _GUJARATI_RE.search(text):
            return "gu"
        words = {w.strip(".,!?;:").lower() for w in text.split()}
        if words & _HINGLISH_WORDS:
            return "hinglish"
    if fallback in ("en", "hinglish", "gu"):
        return fallback
    return "en"


def validate_menu_config(menu_config: dict[str, Any]) -> None:
    """Validate tenant menu_config_json interactive buttons/lists via Pydantic."""
    items = menu_config.get("buttons") or menu_config.get("items") or []
    if not isinstance(items, list):
        raise ValueError("menu_config_json.items/buttons must be a list.")
    if not items:
        return
    if len(items) <= 3:
        ReplyButtonsMessage(
            body_text=str(menu_config.get("greeting", "Welcome! How can we help?")),
            buttons=[
                ReplyButtonItem(
                    id=str(it["id"]),
                    title=str(it["title"]),
                )
                for it in items
            ],
            footer_text=menu_config.get("footer"),
        )
    else:
        ListMessagePayload(
            body_text=str(menu_config.get("greeting", "Welcome! Please choose an option:")),
            button_text=str(menu_config.get("list_button_text", "View Menu")),
            sections=[
                ListSectionItem(
                    title=str(menu_config.get("list_section_title", "Options")),
                    rows=[
                        ListRowItem(
                            id=str(it["id"]),
                            title=str(it["title"]),
                            description=it.get("description"),
                        )
                        for it in items
                    ],
                )
            ],
            footer_text=menu_config.get("footer"),
        )


def build_desk_menu_outbound(tenant: Tenant, lang: str) -> tuple[str, str, dict[str, Any]]:
    """Build (msg_type, body_preview, outbox_payload) from tenant.menu_config_json."""
    cfg = tenant.menu_config_json or {}
    greetings: dict[str, str] = cfg.get("greetings") or {}
    default_body = str(
        greetings.get(lang)
        or cfg.get("greeting")
        or f"Welcome to {tenant.name}! Choose an option below:"
    )
    items = cfg.get("buttons") or cfg.get("items") or []
    if not isinstance(items, list) or not items:
        return "text", default_body, {"body": default_body}

    if len(items) <= 3:
        msg = ReplyButtonsMessage(
            body_text=default_body,
            buttons=[ReplyButtonItem(id=str(it["id"]), title=str(it["title"])) for it in items],
            footer_text=cfg.get("footer"),
        )
        return "interactive_buttons", default_body, {"interactive": msg.model_dump()}

    lst = ListMessagePayload(
        body_text=default_body,
        button_text=str(cfg.get("list_button_text", "View Menu")),
        sections=[
            ListSectionItem(
                title=str(cfg.get("list_section_title", "Options")),
                rows=[
                    ListRowItem(
                        id=str(it["id"]),
                        title=str(it["title"]),
                        description=it.get("description"),
                    )
                    for it in items[:10]
                ],
            )
        ],
        footer_text=cfg.get("footer"),
    )
    return "interactive_list", default_body, {"interactive": lst.model_dump()}


def _localized_lead_prompt(step: str, lang: str) -> str:
    prompts = {
        "name": {
            "en": "Great! Let's book a callback. What is your full name?",
            "hinglish": "Bahut badhiya! Callback book karte hain. Aapka poora naam kya hai?",
            "gu": "સરસ! ચાલો કૉલબેક બુક કરીએ. તમારું પૂરું નામ શું છે?",
        },
        "company": {
            "en": "Thanks! Which company or business are you reaching out from?",
            "hinglish": "Dhanyawad! Aapki company ya business ka naam kya hai?",
            "gu": "આભાર! તમારી કંપની અથવા વ્યવસાયનું નામ શું છે?",
        },
        "notes": {
            "en": "Got it. Briefly share your requirement or preferred time (or type 'skip').",
            "hinglish": (
                "Samajh gaye. Apni requirement ya preferred time likhein (ya 'skip' likhein)."
            ),
            "gu": "સમજાઈ ગયું. તમારી જરૂરિયાત અથવા અનુકૂળ સમય લખો (અથવા 'skip' લખો).",
        },
        "done": {
            "en": "Thank you! Your request has been saved and our team will reach out shortly.",
            "hinglish": (
                "Dhanyawad! Aapki request save ho gayi hai. Hamari team jaldi sampark karegi."
            ),
            "gu": "આભાર! તમારી વિનંતી સાચવવામાં આવી છે. અમારી ટીમ ટૂંક સમયમાં સંપર્ક કરશે.",
        },
    }
    return prompts[step].get(lang, prompts[step]["en"])


async def _handle_lead_capture_step(
    session: AsyncSession,
    *,
    tenant: Tenant,
    contact: Contact,
    conversation: Conversation,
    parsed: ParsedInboundMessage,
    lang: str,
) -> bool:
    text = (parsed.text_body or parsed.interactive_title or "").strip()
    if not text:
        return False

    state_data = dict(conversation.state_data_json or {})
    lead_data = dict(state_data.get("lead_draft") or {})
    step = str(lead_data.get("step", "name"))

    if text.lower() in ("cancel", "menu", "stop"):
        conversation.state = "menu"
        state_data.pop("lead_draft", None)
        conversation.state_data_json = state_data
        msg_type, body, payload = build_desk_menu_outbound(tenant, lang)
        await enqueue_outbound_message(
            session,
            tenant_id=tenant.id,
            conversation_id=conversation.id,
            idempotency_key=f"desk:{tenant.id}:{parsed.wa_message_id}",
            msg_type=msg_type,
            body=body,
            payload=payload,
        )
        return True

    if step == "name":
        lead_data["name"] = text[:160]
        lead_data["step"] = "company"
        state_data["lead_draft"] = lead_data
        conversation.state_data_json = state_data
        reply = _localized_lead_prompt("company", lang)
    elif step == "company":
        lead_data["company"] = text[:160]
        lead_data["step"] = "notes"
        state_data["lead_draft"] = lead_data
        conversation.state_data_json = state_data
        reply = _localized_lead_prompt("notes", lang)
    else:
        notes = None if text.lower() == "skip" else text[:1000]
        lead = Lead(
            tenant_id=tenant.id,
            contact_id=contact.id,
            conversation_id=conversation.id,
            name=lead_data.get("name"),
            phone=contact.wa_id,  # None cleanly preserved for BSUID-only contacts
            company=lead_data.get("company"),
            intent=str(lead_data.get("intent") or "setup_call"),
            notes=notes,
            sheets_sync_status="pending" if tenant.google_sheet_id else "skipped",
        )
        session.add(lead)
        await session.flush()

        if tenant.google_sheet_id:
            session.add(
                OutboxEvent(
                    tenant_id=tenant.id,
                    event_type="sync_lead_to_sheets",
                    idempotency_key=f"sheets:{tenant.id}:{lead.id}",
                    payload_json={"lead_id": lead.id},
                    status="pending",
                )
            )

        conversation.state = "menu"
        state_data.pop("lead_draft", None)
        conversation.state_data_json = state_data
        reply = _localized_lead_prompt("done", lang)

    await enqueue_outbound_message(
        session,
        tenant_id=tenant.id,
        conversation_id=conversation.id,
        idempotency_key=f"desk:{tenant.id}:{parsed.wa_message_id}",
        msg_type="text",
        body=reply,
        payload={"body": reply},
    )
    return True


def _resolve_static_response(cfg: dict[str, Any], *, key_or_text: str, lang: str) -> str | None:
    responses = cfg.get("responses") or {}
    if isinstance(responses, dict) and key_or_text in responses:
        entry = responses[key_or_text]
        if isinstance(entry, dict):
            return str(entry.get(lang) or entry.get("en") or "")
        return str(entry)

    faqs = cfg.get("faqs") or {}
    low = key_or_text.lower()
    if isinstance(faqs, dict):
        for kw, ans in faqs.items():
            if str(kw).lower() in low:
                if isinstance(ans, dict):
                    return str(ans.get(lang) or ans.get("en") or "")
                return str(ans)
    return None


async def try_handle_desk_message(
    session: AsyncSession,
    *,
    tenant: Tenant,
    contact: Contact,
    conversation: Conversation,
    parsed: ParsedInboundMessage,
    force_menu_fallback: bool = False,
) -> bool:
    """Handle inbound message deterministically via Ziva Desk (₹0 LLM cost).

    Returns True when Desk handled the message, False if caller should route to AI.
    """
    features = tenant.enabled_features_json or {}
    if not features.get("desk", False):
        return False

    lang = detect_language(parsed.effective_text, contact.preferred_language)
    contact.preferred_language = lang

    # 1. Active lead-capture flow takes priority.
    if conversation.state == "collecting_lead":
        return await _handle_lead_capture_step(
            session,
            tenant=tenant,
            contact=contact,
            conversation=conversation,
            parsed=parsed,
            lang=lang,
        )

    cfg = tenant.menu_config_json or {}
    raw_text = (parsed.text_body or "").strip()
    low_text = raw_text.lower().strip(".,!?")
    inter_id = parsed.interactive_id

    # 2. Interactive button/list tap
    if inter_id:
        lead_triggers = set(
            cfg.get("lead_trigger_ids")
            or ["book_call", "book_setup_call", "setup_call", "lead"]
        )
        ai_triggers = set(cfg.get("ai_trigger_ids") or ["try_ai", "ai_demo", "ask_ai"])

        if inter_id in lead_triggers:
            conversation.state = "collecting_lead"
            sd = dict(conversation.state_data_json or {})
            sd["lead_draft"] = {"step": "name", "intent": inter_id}
            conversation.state_data_json = sd
            reply = _localized_lead_prompt("name", lang)
            await enqueue_outbound_message(
                session,
                tenant_id=tenant.id,
                conversation_id=conversation.id,
                idempotency_key=f"desk:{tenant.id}:{parsed.wa_message_id}",
                msg_type="text",
                body=reply,
                payload={"body": reply},
            )
            return True

        if inter_id in ai_triggers and features.get("ai", False) and not force_menu_fallback:
            conversation.state = "ai_active"
            prompt_msg = {
                "en": (
                    "You are chatting with an automated assistant. Ask any question about "
                    f"{tenant.name}'s products or pricing, or type 'human' anytime."
                ),
                "hinglish": (
                    "Aap ek automated assistant se baat kar rahe hain. "
                    f"{tenant.name} ke products ya rates poochiye, ya 'human' likhein."
                ),
                "gu": (
                    "તમે ઓટોમેટેડ આસિસ્ટન્ટ સાથે વાત કરી રહ્યા છો. "
                    f"{tenant.name} ના ઉત્પાદનો અથવા ભાવ પૂછો, અથવા 'human' લખો."
                ),
            }[lang]
            await enqueue_outbound_message(
                session,
                tenant_id=tenant.id,
                conversation_id=conversation.id,
                idempotency_key=f"desk:{tenant.id}:{parsed.wa_message_id}",
                msg_type="text",
                body=prompt_msg,
                payload={"body": prompt_msg},
            )
            return True

        static = _resolve_static_response(cfg, key_or_text=inter_id, lang=lang)
        if static:
            await enqueue_outbound_message(
                session,
                tenant_id=tenant.id,
                conversation_id=conversation.id,
                idempotency_key=f"desk:{tenant.id}:{parsed.wa_message_id}",
                msg_type="text",
                body=static,
                payload={"body": static},
            )
            return True

    # 3. Greeting / menu trigger
    if low_text in _GREETINGS:
        conversation.state = "menu"
        msg_type, body, payload = build_desk_menu_outbound(tenant, lang)
        await enqueue_outbound_message(
            session,
            tenant_id=tenant.id,
            conversation_id=conversation.id,
            idempotency_key=f"desk:{tenant.id}:{parsed.wa_message_id}",
            msg_type=msg_type,
            body=body,
            payload=payload,
        )
        return True

    # 4. Deterministic FAQ keyword match (₹0 LLM cost)
    if raw_text:
        static_faq = _resolve_static_response(cfg, key_or_text=raw_text, lang=lang)
        if static_faq:
            await enqueue_outbound_message(
                session,
                tenant_id=tenant.id,
                conversation_id=conversation.id,
                idempotency_key=f"desk:{tenant.id}:{parsed.wa_message_id}",
                msg_type="text",
                body=static_faq,
                payload={"body": static_faq},
            )
            return True

    # 5. Fallback to Desk menu if AI is disabled or quota/cap forced fallback.
    if force_menu_fallback or not features.get("ai", False):
        msg_type, body, payload = build_desk_menu_outbound(tenant, lang)
        await enqueue_outbound_message(
            session,
            tenant_id=tenant.id,
            conversation_id=conversation.id,
            idempotency_key=f"desk:{tenant.id}:{parsed.wa_message_id}",
            msg_type=msg_type,
            body=body,
            payload=payload,
        )
        return True

    return False
