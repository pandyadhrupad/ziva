"""Idempotent demo seed script: python -m scripts.seed.

Honest Parity Rule: docs/PRODUCT_PARITY_INPUT.md is not present in the workspace.
All marketing/pricing facts seeded for ziva-demo are explicitly marked as
configurable placeholders pending human confirmation — zero fabricated live claims
or stale pre-2025 Meta INR rates.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from typing import Any

from sqlalchemy import select

from app.core.config import get_settings
from app.db.models import KnowledgeChunk, KnowledgeDocument, MessageTemplate, Tenant
from app.db.session import DatabaseManager, get_db_manager

ZIVA_DEMO_MENU: dict[str, Any] = {
    "greeting": (
        "Welcome to Ziva by Kushlav Technologies (Vadodara HQ). "
        "Choose an option below to explore Desk, AI, or book a setup call:"
    ),
    "greetings": {
        "en": ("Welcome to Ziva by Kushlav Technologies (Vadodara HQ). Choose an option below:"),
        "hinglish": (
            "Ziva by Kushlav Technologies (Vadodara HQ) mein aapka swagat hai. "
            "Neeche se ek option chunein:"
        ),
        "gu": "Ziva by Kushlav Technologies (Vadodara HQ) માં આપનું સ્વાગત છે. નીચેથી વિકલ્પ પસંદ કરો:",
    },
    "footer": "Demo seed — confirm final copy before launch",
    "buttons": [
        {"id": "tiers_pricing", "title": "Tiers & Pricing"},  # 15 chars <= 20
        {"id": "try_ai_demo", "title": "Try AI Demo"},  # 11 chars <= 20
        {"id": "book_setup_call", "title": "Book Setup Call"},  # 15 chars <= 20
    ],
    "lead_trigger_ids": ["book_setup_call"],
    "ai_trigger_ids": ["try_ai_demo"],
    "responses": {
        "tiers_pricing": {
            "en": (
                "Ziva offers three modular pillars: Desk (menus & lead capture), "
                "AI (grounded rate-card assistant), and Flow "
                "(payment/order alerts & GST invoices). "
                "[PLACEHOLDER: Confirm verified INR pricing & current Meta per-message rates "
                "before production launch.]"
            ),
            "hinglish": (
                "Ziva ke 3 pillars hain: Desk (menus & lead capture), "
                "AI (grounded rate-card assistant), aur Flow (alerts & GST invoices). "
                "[PLACEHOLDER: Live INR pricing confirm karna baaki hai.]"
            ),
            "gu": (
                "Ziva ના 3 મોડ્યુલ છે: Desk, AI, અને Flow. "
                "[PLACEHOLDER: ચકાસાયેલ INR કિંમતો લોન્ચ પહેલાં અપડેટ કરવાની છે.]"
            ),
        },
        "talk_founder": {
            "en": "We have noted your request to talk to the founder. Type 'human' or book a call.",
        },
    },
    "faqs": {
        "google sheet": (
            "Leads captured by Ziva Desk sync retry-safely to Google Sheets when configured."
        ),
        "vadodara": "Kushlav Technologies is headquartered in Vadodara, Gujarat.",
        "founder": "Tap 'Book Setup Call' or reply 'human' to escalate to the founder.",
    },
}

B2B_DEMO_MENU: dict[str, Any] = {
    "greeting": "Welcome to Gujarat Wholesale Snacks (Demo). Select an option:",
    "list_button_text": "Open Catalog",
    "list_section_title": "Wholesale Options",
    "buttons": [
        {"id": "sku_khakhra", "title": "Khakhra Slabs"},
        {"id": "sku_gathiya", "title": "Bhavnagar Gathiya"},
        {"id": "sku_chevdo", "title": "Namkeen Chevdo"},
        {"id": "book_order_call", "title": "Bulk Inquiry"},
    ],
    "lead_trigger_ids": ["book_order_call"],
    "responses": {
        "sku_khakhra": (
            "Khakhra (200g pack) [DEMO]: MOQ 50 packs Rs 48/pack | "
            "MOQ 200 packs Rs 42/pack | GST 12% | Dispatch 2 days."
        ),
        "sku_gathiya": (
            "Bhavnagar Gathiya (500g pack) [DEMO]: MOQ 40 packs Rs 95/pack | "
            "MOQ 150 packs Rs 86/pack | GST 12% | Dispatch 3 days."
        ),
        "sku_chevdo": (
            "Namkeen Chevdo (500g pack) [DEMO]: MOQ 40 packs Rs 105/pack | "
            "MOQ 150 packs Rs 94/pack | GST 12% | Dispatch 2 days."
        ),
    },
}

B2B_STRUCTURED_ITEMS: list[dict[str, Any]] = [
    {
        "sku": "KHAKHRA-200G",
        "name": "Jeera Khakhra 200g",
        "moq_tiers": [
            {"min_qty": 50, "unit_price_inr": 48},
            {"min_qty": 200, "unit_price_inr": 42},
        ],
        "gst_percent": 12,
        "dispatch_days": 2,
        "source_ref": "page_1:table_1:row_1",
    },
    {
        "sku": "GATHIYA-500G",
        "name": "Bhavnagar Gathiya 500g",
        "moq_tiers": [
            {"min_qty": 40, "unit_price_inr": 95},
            {"min_qty": 150, "unit_price_inr": 86},
        ],
        "gst_percent": 12,
        "dispatch_days": 3,
        "source_ref": "page_1:table_1:row_2",
    },
    {
        "sku": "CHEVDO-500G",
        "name": "Namkeen Chevdo 500g",
        "moq_tiers": [
            {"min_qty": 40, "unit_price_inr": 105},
            {"min_qty": 150, "unit_price_inr": 94},
        ],
        "gst_percent": 12,
        "dispatch_days": 2,
        "source_ref": "page_1:table_1:row_3",
    },
]

ZIVA_DEMO_FACTS = (
    "[CONFIGURABLE SEED INPUT — PENDING HUMAN CONFIRMATION]\n"
    "Product: Ziva by Kushlav Technologies (Vadodara HQ).\n"
    "Pillars: Ziva Desk (deterministic menus & Google Sheets lead capture), "
    "Ziva AI (grounded FAQ/rate-card assistant with Pause Lock & 3-bullet brief), "
    "Ziva Flow (commerce/payment alerts, Utility templates, GST invoice PDFs).\n"
    "Escalation: 'Talk to Founder' via human handoff.\n"
    "Pricing Status: Verified live INR pricing and Meta per-message INR rates "
    "must be inserted from confirmed PRODUCT_PARITY_INPUT.md prior to launch."
)


async def _upsert_tenant(db: DatabaseManager, spec: dict[str, Any]) -> Tenant:
    async with db.session_factory() as session:
        existing = (
            await session.execute(select(Tenant).where(Tenant.slug == spec["slug"]))
        ).scalar_one_or_none()
        if existing is None:
            tenant = Tenant(**spec)
            session.add(tenant)
            await session.commit()
            await session.refresh(tenant)
            return tenant
        for key, val in spec.items():
            if key == "slug":
                continue
            setattr(existing, key, val)
        await session.commit()
        await session.refresh(existing)
        return existing


async def _upsert_doc_and_chunks(
    db: DatabaseManager,
    *,
    tenant_id: str,
    filename: str,
    raw_text: str,
    structured_items: list[dict[str, Any]],
    chunks: list[dict[str, Any]],
) -> None:
    digest = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
    async with db.session_factory() as session:
        existing = (
            await session.execute(
                select(KnowledgeDocument).where(
                    KnowledgeDocument.tenant_id == tenant_id,
                    KnowledgeDocument.filename == filename,
                )
            )
        ).scalar_one_or_none()
        if existing is not None and existing.sha256_hash == digest:
            return
        if existing is not None:
            await session.delete(existing)
            await session.flush()

        doc = KnowledgeDocument(
            tenant_id=tenant_id,
            filename=filename,
            sha256_hash=digest,
            page_count=1,
            raw_text=raw_text,
            structured_items_json=structured_items,
        )
        session.add(doc)
        await session.flush()
        for idx, ch in enumerate(chunks):
            session.add(
                KnowledgeChunk(
                    tenant_id=tenant_id,
                    document_id=doc.id,
                    chunk_index=idx,
                    source_ref=ch["source_ref"],
                    chunk_text=ch["text"],
                    keywords_json=ch["keywords"],
                    token_estimate=max(1, len(ch["text"]) // 4),
                )
            )
        await session.commit()


async def _upsert_template(
    db: DatabaseManager,
    *,
    tenant_id: str,
    name: str,
    language_code: str = "en",
    category: str = "UTILITY",
    param_count: int = 0,
) -> None:
    async with db.session_factory() as session:
        existing = (
            await session.execute(
                select(MessageTemplate).where(
                    MessageTemplate.tenant_id == tenant_id,
                    MessageTemplate.name == name,
                    MessageTemplate.language_code == language_code,
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            session.add(
                MessageTemplate(
                    tenant_id=tenant_id,
                    name=name,
                    language_code=language_code,
                    category=category,
                    approval_status="pending",
                    param_count=param_count,
                )
            )
            await session.commit()


async def seed_all(db: DatabaseManager | None = None) -> dict[str, str]:
    """Idempotently seed ziva-demo and b2b-wholesale-demo tenants."""
    manager = db or get_db_manager()
    ziva_phone_id = os.getenv("META_TEST_PHONE_NUMBER_ID") or "100000000000555"

    ziva_demo = await _upsert_tenant(
        manager,
        {
            "slug": "ziva-demo",
            "name": "Ziva by Kushlav Technologies (Demo)",
            "plan_code": "ai",
            "enabled_features_json": {"desk": True, "ai": True, "flow": False},
            "phone_number_id": ziva_phone_id,
            "menu_config_json": ZIVA_DEMO_MENU,
            "system_prompt_rules": (
                "Assist prospects strictly with Ziva Desk, AI, and Flow by Kushlav Technologies. "
                "Do not invent pricing; flag pending confirmation if exact INR pricing is absent."
            ),
            "template_map_json": {"escalation_brief": "staff_escalation_brief"},
            "state_code": "24",
            "invoice_prefix": "ZIV",
        },
    )
    await _upsert_doc_and_chunks(
        manager,
        tenant_id=ziva_demo.id,
        filename="ziva_demo_overview_placeholder.txt",
        raw_text=ZIVA_DEMO_FACTS,
        structured_items=[],
        chunks=[
            {
                "source_ref": "seed:ziva_demo:1",
                "text": ZIVA_DEMO_FACTS,
                "keywords": [
                    "ziva",
                    "desk",
                    "ai",
                    "flow",
                    "vadodara",
                    "founder",
                    "sheets",
                    "pricing",
                ],
            }
        ],
    )
    await _upsert_template(
        manager,
        tenant_id=ziva_demo.id,
        name="staff_escalation_brief",
        param_count=3,
    )

    b2b_demo = await _upsert_tenant(
        manager,
        {
            "slug": "b2b-wholesale-demo",
            "name": "Gujarat B2B Wholesale Snacks (Demo)",
            "plan_code": "flow",
            "enabled_features_json": {"desk": True, "ai": True, "flow": True},
            "phone_number_id": "100000000000556",
            "menu_config_json": B2B_DEMO_MENU,
            "system_prompt_rules": (
                "Quote only exact MOQ tiers, ex-factory prices, GST %, and dispatch lead times "
                "from the Gujarat wholesale snacks rate card. Escalate custom discounts."
            ),
            "template_map_json": {
                "escalation_brief": "staff_escalation_brief",
                "payment_link": "payment_link_reminder",
                "order_update": "order_dispatch_update",
                "invoice": "gst_invoice_delivery",
            },
            "state_code": "24",
            "invoice_prefix": "GWS",
            "legal_name": "Gujarat Wholesale Snacks Pvt Ltd (DEMO)",
            "legal_address": "GIDC Makarpura, Vadodara, Gujarat 390010",
            "gstin": "24AABCD1234E1Z5",
        },
    )
    b2b_text = "\n".join(
        f"{it['sku']} | {it['name']} | MOQ {it['moq_tiers'][0]['min_qty']}->INR "
        f"{it['moq_tiers'][0]['unit_price_inr']}, MOQ {it['moq_tiers'][1]['min_qty']}->INR "
        f"{it['moq_tiers'][1]['unit_price_inr']} | GST {it['gst_percent']}% | "
        f"Dispatch {it['dispatch_days']} days"
        for it in B2B_STRUCTURED_ITEMS
    )
    await _upsert_doc_and_chunks(
        manager,
        tenant_id=b2b_demo.id,
        filename="b2b_snacks_rate_card_demo.pdf",
        raw_text=b2b_text,
        structured_items=B2B_STRUCTURED_ITEMS,
        chunks=[
            {
                "source_ref": it["source_ref"],
                "text": (
                    f"{it['sku']} {it['name']}: "
                    f"MOQ {it['moq_tiers'][0]['min_qty']} packs at "
                    f"Rs {it['moq_tiers'][0]['unit_price_inr']}/pack; "
                    f"MOQ {it['moq_tiers'][1]['min_qty']} packs at "
                    f"Rs {it['moq_tiers'][1]['unit_price_inr']}/pack; "
                    f"GST {it['gst_percent']}%; Dispatch {it['dispatch_days']} days."
                ),
                "keywords": [
                    it["sku"].lower(),
                    *it["name"].lower().split(),
                    "price",
                    "moq",
                    "gst",
                    "dispatch",
                ],
            }
            for it in B2B_STRUCTURED_ITEMS
        ],
    )
    for tpl_name, p_count in (
        ("staff_escalation_brief", 3),
        ("payment_link_reminder", 3),
        ("order_dispatch_update", 3),
        ("gst_invoice_delivery", 2),
    ):
        await _upsert_template(
            manager,
            tenant_id=b2b_demo.id,
            name=tpl_name,
            param_count=p_count,
        )

    return {"ziva-demo": ziva_demo.id, "b2b-wholesale-demo": b2b_demo.id}


async def _main() -> None:
    settings = get_settings()
    db = DatabaseManager(settings)
    try:
        ids = await seed_all(db)
        print(f"Seeded tenants idempotently: {ids}")
    finally:
        await db.dispose()


if __name__ == "__main__":
    asyncio.run(_main())
