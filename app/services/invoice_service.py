"""Pure-Python GST invoice PDF generator (fpdf2 + uharfbuzz + bundled Noto TTFs).

NOTE: Rule 46 CGST-oriented fields and tax calculations are implemented with
Decimal precision and immutable DB snapshots. Legal/CA review is mandatory before
issuing live tax invoices (including credit/debit notes & e-invoicing thresholds).
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from fpdf import FPDF
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import indian_financial_year, utc_now
from app.db.models import Contact, Invoice, Tenant

FONTS_DIR = Path(__file__).resolve().parents[1] / "assets" / "fonts"
FONT_FILES = {
    "regular": FONTS_DIR / "NotoSans-Regular.ttf",
    "bold": FONTS_DIR / "NotoSans-Bold.ttf",
    "gujarati": FONTS_DIR / "NotoSansGujarati-Regular.ttf",
    "devanagari": FONTS_DIR / "NotoSansDevanagari-Regular.ttf",
}

_INV_NUM_ALLOWED_RE = re.compile(r"[^A-Z0-9\-/]")


def assert_bundled_fonts_valid() -> dict[str, Path]:
    """Verify all required Noto TTF fonts exist and have valid TrueType/OpenType headers."""
    for label, path in FONT_FILES.items():
        if not path.is_file():
            raise FileNotFoundError(f"Missing required bundled font '{label}': {path}")
        raw_head = path.read_bytes()[:4]
        if raw_head not in (b"\x00\x01\x00\x00", b"OTTO", b"true"):
            raise ValueError(f"Bundled font '{label}' is corrupt or invalid TTF/OTF: {path}")
    return FONT_FILES


def _q2(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _q0(value: Decimal) -> Decimal:
    return value.quantize(Decimal("1"), rounding=ROUND_HALF_UP)


@dataclass(slots=True)
class GSTLineItem:
    description: str
    hsn_sac: str
    quantity: Decimal
    uqc: str
    unit_price: Decimal
    gst_rate_percent: Decimal
    taxable_value: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    line_total: Decimal


@dataclass(slots=True)
class GSTCalculation:
    is_interstate: bool
    line_items: list[GSTLineItem]
    taxable_value: Decimal
    cgst_amount: Decimal
    sgst_amount: Decimal
    igst_amount: Decimal
    rounding_adjustment: Decimal
    total_amount: Decimal


def compute_gst_totals(
    *,
    seller_state_code: str,
    place_of_supply_code: str,
    raw_items: list[dict[str, Any]],
    round_to_rupee: bool = True,
) -> GSTCalculation:
    """Compute exact Decimal CGST+SGST (intra-state) or IGST (inter-state) totals."""
    s_code = seller_state_code.strip().zfill(2)
    pos_code = place_of_supply_code.strip().zfill(2)
    is_interstate = s_code != pos_code

    items: list[GSTLineItem] = []
    tot_taxable = Decimal("0.00")
    tot_cgst = Decimal("0.00")
    tot_sgst = Decimal("0.00")
    tot_igst = Decimal("0.00")

    for raw in raw_items:
        qty = Decimal(str(raw.get("quantity", 1)))
        unit_price = Decimal(str(raw.get("unit_price", 0)))
        gst_rate = Decimal(str(raw.get("gst_rate_percent", raw.get("gst_rate", 0))))
        taxable = _q2(qty * unit_price)
        tax_amt = _q2(taxable * gst_rate / Decimal("100"))
        if is_interstate:
            cgst = Decimal("0.00")
            sgst = Decimal("0.00")
            igst = tax_amt
        else:
            cgst = _q2(tax_amt / Decimal("2"))
            sgst = _q2(tax_amt - cgst)
            igst = Decimal("0.00")
        line_total = _q2(taxable + cgst + sgst + igst)

        tot_taxable += taxable
        tot_cgst += cgst
        tot_sgst += sgst
        tot_igst += igst

        items.append(
            GSTLineItem(
                description=str(raw.get("description") or "Goods/Services"),
                hsn_sac=str(raw.get("hsn_sac") or "998314"),
                quantity=qty,
                uqc=str(raw.get("uqc") or "NOS"),
                unit_price=_q2(unit_price),
                gst_rate_percent=_q2(gst_rate),
                taxable_value=taxable,
                cgst=cgst,
                sgst=sgst,
                igst=igst,
                line_total=line_total,
            )
        )

    pre_round = _q2(tot_taxable + tot_cgst + tot_sgst + tot_igst)
    if round_to_rupee:
        final_total = _q2(_q0(pre_round))
        rounding_adj = _q2(final_total - pre_round)
    else:
        final_total = pre_round
        rounding_adj = Decimal("0.00")

    return GSTCalculation(
        is_interstate=is_interstate,
        line_items=items,
        taxable_value=_q2(tot_taxable),
        cgst_amount=_q2(tot_cgst),
        sgst_amount=_q2(tot_sgst),
        igst_amount=_q2(tot_igst),
        rounding_adjustment=rounding_adj,
        total_amount=final_total,
    )


def _format_invoice_number(prefix: str, financial_year: str, seq: int) -> str:
    """Build Rule-46 compatible invoice number <= 16 chars (A-Z 0-9 - /)."""
    clean_prefix = _INV_NUM_ALLOWED_RE.sub("", prefix.upper())[:4] or "ZIV"
    # '2026-27' -> '2627'
    fy_short = "".join(ch for ch in financial_year[2:] if ch.isdigit())[:4]
    candidate = f"{clean_prefix}/{fy_short}/{seq:04d}"
    if len(candidate) > 16:
        candidate = f"{clean_prefix}/{fy_short}/{seq:03d}"[:16]
    return candidate


def _render_gst_invoice_pdf_sync(
    *,
    invoice_number: str,
    financial_year: str,
    issue_date_str: str,
    seller_snapshot: dict[str, Any],
    buyer_name: str,
    buyer_gstin: str | None,
    buyer_address: str,
    place_of_supply_code: str,
    is_interstate: bool,
    reverse_charge: bool,
    line_items: list[dict[str, Any]],
    taxable_value: Decimal,
    cgst_amount: Decimal,
    sgst_amount: Decimal,
    igst_amount: Decimal,
    rounding_adjustment: Decimal,
    total_amount: Decimal,
) -> bytes:
    """Render GST Tax Invoice PDF using fpdf2 + uharfbuzz shaping + bundled Noto TTFs."""
    fonts = assert_bundled_fonts_valid()

    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_font("NotoSans", "", str(fonts["regular"]))
    pdf.add_font("NotoSans", "B", str(fonts["bold"]))
    pdf.add_font("NotoGujarati", "", str(fonts["gujarati"]))
    pdf.add_font("NotoDevanagari", "", str(fonts["devanagari"]))
    pdf.set_text_shaping(True)
    pdf.set_fallback_fonts(["NotoGujarati", "NotoDevanagari"])

    pdf.add_page()
    pdf.set_font("NotoSans", "B", 16)
    pdf.cell(0, 10, "TAX INVOICE", align="C", new_x="LMARGIN", new_y="NEXT")

    pdf.set_font("NotoSans", "", 9)
    pdf.cell(
        0,
        5,
        f"Invoice No: {invoice_number}   |   FY: {financial_year}   |   Date: {issue_date_str}",
        align="C",
        new_x="LMARGIN",
        new_y="NEXT",
    )
    pdf.ln(4)

    # Seller / Buyer details
    pdf.set_font("NotoSans", "B", 10)
    pdf.cell(95, 6, "Seller (Supplier Details)", border=1)
    pdf.cell(95, 6, "Buyer (Recipient Details)", border=1, new_x="LMARGIN", new_y="NEXT")

    pdf.set_font("NotoSans", "", 9)
    seller_text = (
        f"{seller_snapshot.get('legal_name', '')}\n"
        f"{seller_snapshot.get('legal_address', '')}\n"
        f"GSTIN: {seller_snapshot.get('gstin') or 'N/A'}\n"
        f"State Code: {seller_snapshot.get('state_code', '')}"
    )
    buyer_text = (
        f"{buyer_name}\n"
        f"{buyer_address}\n"
        f"GSTIN: {buyer_gstin or 'Unregistered'}\n"
        f"Place of Supply Code: {place_of_supply_code} "
        f"({'Inter-State IGST' if is_interstate else 'Intra-State CGST+SGST'})"
    )
    y_start = pdf.get_y()
    pdf.multi_cell(95, 5, seller_text, border=1)
    y_left = pdf.get_y()
    pdf.set_xy(105, y_start)
    pdf.multi_cell(95, 5, buyer_text, border=1)
    y_right = pdf.get_y()
    pdf.set_y(max(y_left, y_right) + 3)

    pdf.set_font("NotoSans", "", 9)
    pdf.cell(
        0,
        6,
        f"Tax Payable on Reverse Charge: {'Yes' if reverse_charge else 'No'}",
        new_x="LMARGIN",
        new_y="NEXT",
    )
    pdf.ln(2)

    # Line items header
    col_widths = [64, 18, 16, 12, 22, 16, 20, 22]
    headers = ["Description", "HSN/SAC", "Qty", "UQC", "Rate (₹)", "GST %", "Tax (₹)", "Total (₹)"]
    pdf.set_font("NotoSans", "B", 8)
    for w, h in zip(col_widths, headers, strict=True):
        pdf.cell(w, 7, h, border=1, align="C")
    pdf.ln()

    pdf.set_font("NotoSans", "", 8)
    for item in line_items:
        tax_sum = (
            Decimal(str(item["cgst"])) + Decimal(str(item["sgst"])) + Decimal(str(item["igst"]))
        )
        row_vals = [
            str(item["description"])[:36],
            str(item["hsn_sac"]),
            str(item["quantity"]),
            str(item["uqc"]),
            f"₹ {item['unit_price']}",
            f"{item['gst_rate_percent']}%",
            f"₹ {tax_sum:.2f}",
            f"₹ {item['line_total']}",
        ]
        aligns = ["L", "C", "R", "C", "R", "R", "R", "R"]
        for w, val, al in zip(col_widths, row_vals, aligns, strict=True):
            pdf.cell(w, 7, val, border=1, align=al)
        pdf.ln()

    pdf.ln(4)
    totals = [
        ("Taxable Value", f"₹ {taxable_value:.2f}"),
        ("CGST", f"₹ {cgst_amount:.2f}"),
        ("SGST", f"₹ {sgst_amount:.2f}"),
        ("IGST", f"₹ {igst_amount:.2f}"),
        ("Rounding Adjustment", f"₹ {rounding_adjustment:.2f}"),
        ("Grand Total (INR)", f"₹ {total_amount:.2f}"),
    ]
    for label, val in totals:
        is_grand = label.startswith("Grand")
        pdf.set_font("NotoSans", "B" if is_grand else "", 10 if is_grand else 9)
        pdf.cell(140, 6, label, border=1, align="R")
        pdf.cell(50, 6, val, border=1, align="R", new_x="LMARGIN", new_y="NEXT")

    pdf.ln(10)
    pdf.set_font("NotoSans", "", 8)
    pdf.cell(
        0,
        5,
        "Note: Generated electronically. "
        "Subject to Chartered Accountant / Rule 46 CGST verification.",
        new_x="LMARGIN",
        new_y="NEXT",
    )
    pdf.ln(8)
    pdf.set_font("NotoSans", "B", 9)
    pdf.cell(
        0,
        6,
        f"For {seller_snapshot.get('legal_name', '')}",
        align="R",
        new_x="LMARGIN",
        new_y="NEXT",
    )
    pdf.ln(8)
    pdf.set_font("NotoSans", "", 9)
    pdf.cell(0, 6, "Authorized Signatory", align="R", new_x="LMARGIN", new_y="NEXT")

    return bytes(pdf.output())


async def create_or_get_gst_invoice(
    session: AsyncSession,
    *,
    tenant: Tenant,
    flow_event_id: str | None,
    contact: Contact | None,
    buyer_name: str,
    buyer_gstin: str | None,
    buyer_address: str,
    place_of_supply_code: str,
    line_items_input: list[dict[str, Any]],
    reverse_charge: bool = False,
) -> tuple[Invoice, bytes]:
    """Create an idempotent GST invoice tied to flow_event_id and render PDF bytes."""
    if flow_event_id is not None:
        existing = (
            await session.execute(select(Invoice).where(Invoice.flow_event_id == flow_event_id))
        ).scalar_one_or_none()
        if existing is not None:
            pdf_bytes = await asyncio.to_thread(
                _render_gst_invoice_pdf_sync,
                invoice_number=existing.invoice_number,
                financial_year=existing.financial_year,
                issue_date_str=existing.created_at.strftime("%Y-%m-%d"),
                seller_snapshot=existing.seller_snapshot_json,
                buyer_name=existing.buyer_name,
                buyer_gstin=existing.buyer_gstin,
                buyer_address=existing.buyer_address,
                place_of_supply_code=existing.place_of_supply_code,
                is_interstate=existing.is_interstate,
                reverse_charge=existing.reverse_charge,
                line_items=existing.line_items_json,
                taxable_value=Decimal(str(existing.taxable_value)),
                cgst_amount=Decimal(str(existing.cgst_amount)),
                sgst_amount=Decimal(str(existing.sgst_amount)),
                igst_amount=Decimal(str(existing.igst_amount)),
                rounding_adjustment=Decimal(str(existing.rounding_adjustment)),
                total_amount=Decimal(str(existing.total_amount)),
            )
            return existing, pdf_bytes

    # Service-layer tenant match guard for nullable single-column contact_id FK.
    if contact is not None and contact.tenant_id != tenant.id:
        raise ValueError("Invoice contact_id does not belong to tenant.")

    now = utc_now()
    fy = indian_financial_year(now)
    current_count = (
        await session.execute(
            select(func.count())
            .select_from(Invoice)
            .where(Invoice.tenant_id == tenant.id, Invoice.financial_year == fy)
        )
    ).scalar_one()
    inv_num = _format_invoice_number(tenant.invoice_prefix, fy, int(current_count) + 1)

    seller_snapshot: dict[str, Any] = {
        "legal_name": tenant.legal_name or tenant.name,
        "legal_address": tenant.legal_address or "",
        "gstin": tenant.gstin or "",
        "state_code": (tenant.state_code or "24").strip().zfill(2),
    }

    calc = compute_gst_totals(
        seller_state_code=seller_snapshot["state_code"],
        place_of_supply_code=place_of_supply_code,
        raw_items=line_items_input,
        round_to_rupee=True,
    )
    items_json = [
        {
            "description": it.description,
            "hsn_sac": it.hsn_sac,
            "quantity": str(it.quantity),
            "uqc": it.uqc,
            "unit_price": f"{it.unit_price:.2f}",
            "gst_rate_percent": f"{it.gst_rate_percent:.2f}",
            "taxable_value": f"{it.taxable_value:.2f}",
            "cgst": f"{it.cgst:.2f}",
            "sgst": f"{it.sgst:.2f}",
            "igst": f"{it.igst:.2f}",
            "line_total": f"{it.line_total:.2f}",
        }
        for it in calc.line_items
    ]

    pdf_bytes = await asyncio.to_thread(
        _render_gst_invoice_pdf_sync,
        invoice_number=inv_num,
        financial_year=fy,
        issue_date_str=now.strftime("%Y-%m-%d"),
        seller_snapshot=seller_snapshot,
        buyer_name=buyer_name,
        buyer_gstin=buyer_gstin,
        buyer_address=buyer_address,
        place_of_supply_code=place_of_supply_code.strip().zfill(2),
        is_interstate=calc.is_interstate,
        reverse_charge=reverse_charge,
        line_items=items_json,
        taxable_value=calc.taxable_value,
        cgst_amount=calc.cgst_amount,
        sgst_amount=calc.sgst_amount,
        igst_amount=calc.igst_amount,
        rounding_adjustment=calc.rounding_adjustment,
        total_amount=calc.total_amount,
    )
    pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()

    invoice = Invoice(
        tenant_id=tenant.id,
        flow_event_id=flow_event_id,
        contact_id=contact.id if contact else None,
        financial_year=fy,
        invoice_number=inv_num,
        seller_snapshot_json=seller_snapshot,
        buyer_name=buyer_name[:200],
        buyer_gstin=buyer_gstin[:20] if buyer_gstin else None,
        buyer_address=buyer_address,
        place_of_supply_code=place_of_supply_code.strip().zfill(2),
        is_interstate=calc.is_interstate,
        reverse_charge=reverse_charge,
        line_items_json=items_json,
        taxable_value=calc.taxable_value,
        cgst_amount=calc.cgst_amount,
        sgst_amount=calc.sgst_amount,
        igst_amount=calc.igst_amount,
        rounding_adjustment=calc.rounding_adjustment,
        total_amount=calc.total_amount,
        pdf_sha256=pdf_sha,
        status="issued",
        created_at=now,
    )
    session.add(invoice)
    await session.flush()
    return invoice, pdf_bytes
