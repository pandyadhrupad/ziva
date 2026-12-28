# Ziva API (`ziva-api`) — Architecture Decision Records (ADRs)

## ADR-001: PostgreSQL Durable Inbox / Outbox + Standalone Worker
- **Decision:** Persist all validated webhooks in `webhook_events` and outbound side effects in `outbox_events` before returning `200 OK`; process via `python -m app.worker` (optional `RUN_INLINE_WORKER=true` for local/single-service dev backed by PostgreSQL).
- **Rationale:** Zero extra infrastructure (no Redis/Kafka/Celery) while eliminating `BackgroundTasks` data loss on container restarts or scale-to-zero events.

## ADR-002: SQLite (`aiosqlite`) + PostgreSQL (`asyncpg`) Parity
- **Decision:** Default local dev & unit tests use SQLite WAL with `PRAGMA foreign_keys=ON`, `busy_timeout=5000`, `UTCDateTime` `TypeDecorator`, generic `JSON`, `render_as_batch=True` migrations, and dialect-aware row claiming; production uses PostgreSQL.
- **Rationale:** Fast zero-dependency local dev on Windows 11 while enforcing real FK integrity and matching PostgreSQL production semantics. Cloud Run production strictly requires PostgreSQL.

## ADR-003: Single Meta App Multi-Tenant Routing
- **Decision:** v1 operates under a single Meta App (`META_APP_SECRET` verifies inbound webhooks) and routes strictly by `entry[].changes[].value.metadata.phone_number_id` mapped to active `tenants.phone_number_id`.
- **Rationale:** Simplifies v1 onboarding and secret rotation; swapping from `+1 555` test number to `+91` or adding tenants requires zero code changes. Revisit if moving to full Meta Tech Provider per-app model.

## ADR-004: `fpdf2` + `uharfbuzz` with Bundled Real Noto TTF Fonts
- **Decision:** Generate GST invoice PDFs with `fpdf2` + `uharfbuzz` text shaping and bundled `NotoSans-Regular`, `NotoSans-Bold`, `NotoSansGujarati-Regular`, and `NotoSansDevanagari-Regular` TTFs.
- **Rationale:** Precompiled Windows/Linux wheels with zero GTK/Cairo system dependency (unlike WeasyPrint) while rendering `₹` (`U+20B9`), Gujarati, and Devanagari accurately. Tests fail loudly if fonts are missing or invalid.

## ADR-005: Fail-Closed Per-Tenant Credentials & Secrets
- **Decision:** Missing `tenant.access_token_encrypted` never falls back to another tenant's token. Startup fails fast in non-test environments if required secrets are absent.
- **Rationale:** Prevents accidental cross-tenant sends and insecure default deployments. Dev fallback is tightly constrained (`APP_ENV in ("local","test")`, `ALLOW_DEV_TOKEN_FALLBACK=true`, matching `DEV_FALLBACK_TENANT_SLUG`).

## ADR-006: Zero-Reasoning Low-Cost LLM Default & Deterministic Fact Validation
- **Decision:** Default Gemini native adapter to `gemini-2.5-flash-lite` with `thinkingBudget=0`, `max_output_tokens <= 400`, structured JSON output, and deterministic DB validation of quoted prices/MOQs/SKUs/GST.
- **Rationale:** Keeps marginal LLM cost negligible (₹0 idle) while never trusting model self-reported confidence for commercial quotes.

## ADR-007: Uncertain-Send Safety (`outcome_unknown`)
- **Decision:** Retry definite pre-acceptance failures (`ConnectError`, HTTP `429`/`503`), but transition read timeouts or dropped connections after dispatch to `outcome_unknown` instead of blindly resending.
- **Rationale:** Duplicate WhatsApp customer messages or payment reminders harm trust more than requiring alert-driven reconciliation.

## ADR-008: Exempt Valid Signed Meta Webhooks from Edge HTTP `429`
- **Decision:** Apply HTTP `429` edge rate limiting only to `/admin/*` and unauthenticated/invalid-signature floods; throttle abusive customers inside the worker.
- **Rationale:** Meta retries non-`200` webhook responses (including `429` and `403`) for up to 7 days, causing retry storms.

## ADR-009: Full 2026 WhatsApp BSUID / Username Contract
- **Decision:** Support `wa_id`, `bsuid` (`user_id`/`from_user_id`), `parent_user_id`, and `username`; normalize `""` -> `None`; enforce paired-ID-only contact linking; send `"recipient_type": "individual", "recipient": "<bsuid>"` when `wa_id` is absent.
- **Rationale:** Ready for WhatsApp username/BSUID privacy rollout without breaking phone-number flows.

## ADR-010: Honest Parity Rule for `ziva.dhrupad.dev` & Meta INR Rates
- **Decision:** Because `docs/PRODUCT_PARITY_INPUT.md` is not present in the workspace, do not fabricate live marketing copy or pre-2025 Meta INR rates; mark seeded facts/pricing inputs clearly as configurable placeholders pending human confirmation.
- **Rationale:** Prevents shipping stale or invented commercial claims.

## ADR-011: Windows PowerShell 5.1 Tooling & Python 3.13
- **Decision:** All local commands in docs and scripts follow Windows PowerShell 5.1 syntax (`;`, `$env:VAR`, `curl.exe --data-binary "@file.json"`). Local runtime uses Python 3.13 (3.11+ supported).
- **Rationale:** Matches the target developer environment cleanly.

## ADR-012: Tenant-Scoped Deletion with Non-PII Tombstones
- **Decision:** Hard-delete `contacts` (cascading child records), detach `invoices`, scrub PII from `flow_events`, `webhook_events`, and `outbox_events` while retaining non-PII `dedupe_key`/`idempotency_key` tombstones, redact `notification_attempts`, and return a non-PII deletion receipt.
- **Rationale:** Satisfies DPDP deletion readiness while preventing webhook replay resurrection and preserving statutory GST invoice numbering integrity.
