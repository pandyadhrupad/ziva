"""Hardened PDF ingestion, atomic chunk replacement, and multilingual retrieval."""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import re
from dataclasses import dataclass
from typing import Any

import pdfplumber
from pypdf import PdfReader
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ZivaError
from app.db.models import KnowledgeChunk, KnowledgeDocument

logger = logging.getLogger(__name__)

_DIGIT_TRANS = str.maketrans("૦૧૨૩૪૫૬૭૮૯०१२३४५६७८९", "01234567890123456789")

_SYNONYM_MAP: dict[str, str] = {
    "bhav": "price",
    "kimat": "price",
    "rate": "price",
    "rates": "price",
    "cost": "price",
    "mrp": "price",
    "ભાવ": "price",
    "કીમત": "price",
    "કિંમત": "price",
    "दाम": "price",
    "भाव": "price",
    "ટેક્સ": "gst",
    "tax": "gst",
    "ડિસ્પેચ": "dispatch",
    "delivery": "dispatch",
    "shipping": "dispatch",
    "lead": "dispatch",
    "ઓછામાં": "moq",
    "minimum": "moq",
    "min": "moq",
    "qty": "moq",
    "quantity": "moq",
    "પેક": "pack",
    "packs": "pack",
}

_TOKEN_RE = re.compile(r"[\w\u0A80-\u0AFF\u0900-\u097F-]+")


def normalize_query_text(text: str) -> str:
    """Normalize Gujarati/Devanagari numerals to ASCII digits and lowercase."""
    return text.translate(_DIGIT_TRANS).lower()


def extract_keywords(text: str) -> list[str]:
    norm = normalize_query_text(text)
    tokens: set[str] = set()
    for tok in _TOKEN_RE.findall(norm):
        if len(tok) < 2 and not tok.isdigit():
            continue
        tokens.add(tok)
        if tok in _SYNONYM_MAP:
            tokens.add(_SYNONYM_MAP[tok])
    return sorted(tokens)


@dataclass(slots=True)
class ExtractedPDF:
    page_count: int
    raw_text: str
    chunks: list[dict[str, Any]]
    structured_items: list[dict[str, Any]]


def _extract_pdf_sync(content: bytes, *, max_pages: int) -> ExtractedPDF:
    """Synchronous pdfplumber + pypdf fallback extraction (invoked via asyncio.to_thread)."""
    if not content.startswith(b"%PDF-"):
        raise ZivaError(
            "Uploaded file is not a valid PDF (missing %PDF- signature).",
            code="invalid_pdf",
            status_code=422,
        )

    # Check encryption / corruption first via pypdf.
    try:
        reader = PdfReader(io.BytesIO(content))
        if reader.is_encrypted:
            raise ZivaError(
                "Encrypted/password-protected PDFs are not supported.",
                code="encrypted_pdf",
                status_code=422,
            )
        page_count = len(reader.pages)
    except ZivaError:
        raise
    except Exception as exc:
        raise ZivaError(
            "Corrupt or unreadable PDF file.",
            code="corrupt_pdf",
            status_code=422,
        ) from exc

    if page_count == 0:
        raise ZivaError("PDF contains zero pages.", code="empty_pdf", status_code=422)
    if page_count > max_pages:
        raise ZivaError(
            f"PDF exceeds maximum allowed page count ({max_pages}).",
            code="pdf_too_many_pages",
            status_code=422,
        )

    all_text_parts: list[str] = []
    chunks: list[dict[str, Any]] = []
    structured_items: list[dict[str, Any]] = []

    try:
        with pdfplumber.open(io.BytesIO(content)) as pdf:
            for p_idx, page in enumerate(pdf.pages, start=1):
                page_text = (page.extract_text() or "").strip()
                if page_text:
                    all_text_parts.append(page_text)
                    chunks.append(
                        {
                            "source_ref": f"page_{p_idx}:text",
                            "chunk_text": page_text[:1800],
                            "keywords": extract_keywords(page_text),
                        }
                    )

                tables = page.extract_tables() or []
                for t_idx, table in enumerate(tables, start=1):
                    if not table or len(table) < 2:
                        continue
                    headers = [str(c or "").strip() for c in table[0]]
                    for r_idx, row in enumerate(table[1:], start=1):
                        cells = [str(c or "").strip() for c in row]
                        if not any(cells):
                            continue
                        src_ref = f"page_{p_idx}:table_{t_idx}:row_{r_idx}"
                        row_dict = {
                            (headers[i] if i < len(headers) and headers[i] else f"col_{i + 1}"): val
                            for i, val in enumerate(cells)
                        }
                        row_dict["source_ref"] = src_ref
                        structured_items.append(row_dict)
                        row_text = " | ".join(
                            f"{k}: {v}" for k, v in row_dict.items() if k != "source_ref"
                        )
                        chunks.append(
                            {
                                "source_ref": src_ref,
                                "chunk_text": row_text,
                                "keywords": extract_keywords(row_text),
                            }
                        )
    except Exception:
        logger.warning("pdfplumber extraction failed; falling back to pypdf", exc_info=True)

    if not all_text_parts:
        for p_idx, reader_page in enumerate(reader.pages, start=1):
            txt = (reader_page.extract_text() or "").strip()
            if txt:
                all_text_parts.append(txt)
                chunks.append(
                    {
                        "source_ref": f"page_{p_idx}:pypdf",
                        "chunk_text": txt[:1800],
                        "keywords": extract_keywords(txt),
                    }
                )

    raw_text = "\n\n".join(all_text_parts).strip()
    if not raw_text and not structured_items:
        raise ZivaError(
            "PDF contains no extractable text (scanned/image-only PDFs are unsupported in v1).",
            code="scanned_pdf_unsupported",
            status_code=422,
        )

    return ExtractedPDF(
        page_count=page_count,
        raw_text=raw_text,
        chunks=chunks,
        structured_items=structured_items,
    )


async def ingest_pdf_document(
    session: AsyncSession,
    *,
    tenant_id: str,
    filename: str,
    content: bytes,
    max_bytes: int,
    max_pages: int,
) -> tuple[KnowledgeDocument, int]:
    """Validate, extract PDF in threadpool, and replace tenant chunks atomically."""
    if len(content) > max_bytes:
        raise ZivaError(
            f"PDF exceeds maximum upload size ({max_bytes} bytes).",
            code="pdf_too_large",
            status_code=413,
        )
    if not content:
        raise ZivaError("Empty PDF upload.", code="empty_pdf", status_code=422)

    extracted = await asyncio.to_thread(_extract_pdf_sync, content, max_pages=max_pages)
    sha256_hex = hashlib.sha256(content).hexdigest()
    safe_name = filename.strip()[:255] or "rate_card.pdf"

    # Atomic replacement inside caller's single DB transaction.
    existing_ids = (
        (
            await session.execute(
                select(KnowledgeDocument.id).where(
                    KnowledgeDocument.tenant_id == tenant_id,
                    KnowledgeDocument.filename == safe_name,
                )
            )
        )
        .scalars()
        .all()
    )
    if existing_ids:
        await session.execute(
            delete(KnowledgeChunk).where(
                KnowledgeChunk.tenant_id == tenant_id,
                KnowledgeChunk.document_id.in_(existing_ids),
            )
        )
        await session.execute(
            delete(KnowledgeDocument).where(
                KnowledgeDocument.tenant_id == tenant_id,
                KnowledgeDocument.id.in_(existing_ids),
            )
        )

    doc = KnowledgeDocument(
        tenant_id=tenant_id,
        filename=safe_name,
        sha256_hash=sha256_hex,
        page_count=extracted.page_count,
        raw_text=extracted.raw_text,
        structured_items_json=extracted.structured_items,
    )
    session.add(doc)
    await session.flush()

    for idx, ch in enumerate(extracted.chunks):
        text = str(ch["chunk_text"])
        session.add(
            KnowledgeChunk(
                tenant_id=tenant_id,
                document_id=doc.id,
                chunk_index=idx,
                source_ref=str(ch["source_ref"])[:120],
                chunk_text=text,
                keywords_json=list(ch["keywords"]),
                token_estimate=max(1, len(text) // 4),
            )
        )
    await session.flush()
    return doc, len(extracted.chunks)


@dataclass(slots=True)
class RetrievedContext:
    chunks: list[KnowledgeChunk]
    structured_items: list[dict[str, Any]]
    context_text: str
    allowed_numbers: set[str]
    allowed_skus: set[str]


_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
_SKU_RE = re.compile(r"\b[A-Z]{2,}[A-Z0-9]*-[A-Z0-9-]+\b")


def _extract_numbers_and_skus(text: str) -> tuple[set[str], set[str]]:
    norm = normalize_query_text(text)
    nums = {
        m.group(0).rstrip("0").rstrip(".") if "." in m.group(0) else m.group(0)
        for m in _NUM_RE.finditer(norm)
    }
    # Keep canonical decimal form too if present
    raw_nums = {m.group(0) for m in _NUM_RE.finditer(norm)}
    skus = {m.group(0).upper() for m in _SKU_RE.finditer(text)}
    return nums | raw_nums, skus


async def retrieve_tenant_context(
    session: AsyncSession,
    *,
    tenant_id: str,
    query: str,
    small_catalog_token_budget: int = 2000,
    max_chunks: int = 8,
) -> RetrievedContext:
    """Multilingual deterministic retrieval strictly scoped to tenant_id."""
    all_chunks = list(
        (
            await session.execute(
                select(KnowledgeChunk)
                .where(KnowledgeChunk.tenant_id == tenant_id)
                .order_by(KnowledgeChunk.chunk_index.asc())
            )
        )
        .scalars()
        .all()
    )
    all_docs = list(
        (
            await session.execute(
                select(KnowledgeDocument).where(KnowledgeDocument.tenant_id == tenant_id)
            )
        )
        .scalars()
        .all()
    )
    structured_items: list[dict[str, Any]] = []
    for doc in all_docs:
        if isinstance(doc.structured_items_json, list):
            structured_items.extend(doc.structured_items_json)

    q_keywords = set(extract_keywords(query))
    scored: list[tuple[int, KnowledgeChunk]] = []
    for ch in all_chunks:
        ch_kw = set(ch.keywords_json or [])
        overlap = len(q_keywords & ch_kw)
        if overlap > 0:
            scored.append((overlap, ch))
    scored.sort(key=lambda pair: (-pair[0], pair[1].chunk_index))

    total_tokens = sum(ch.token_estimate for ch in all_chunks)
    if (len(scored) < 2 and total_tokens < small_catalog_token_budget) or (
        total_tokens < small_catalog_token_budget and len(all_chunks) <= max_chunks
    ):
        selected = all_chunks[:max_chunks]
    else:
        selected = [ch for _, ch in scored[:max_chunks]] or all_chunks[: min(3, len(all_chunks))]

    lines: list[str] = []
    allowed_nums: set[str] = set()
    allowed_skus: set[str] = set()
    for ch in selected:
        lines.append(f"[{ch.source_ref}] {ch.chunk_text}")
        n, s = _extract_numbers_and_skus(ch.chunk_text)
        allowed_nums |= n
        allowed_skus |= s

    for item in structured_items:
        item_str = str(item)
        n, s = _extract_numbers_and_skus(item_str)
        allowed_nums |= n
        allowed_skus |= s

    return RetrievedContext(
        chunks=selected,
        structured_items=structured_items,
        context_text="\n".join(lines),
        allowed_numbers=allowed_nums,
        allowed_skus=allowed_skus,
    )
