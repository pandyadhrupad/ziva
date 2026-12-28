# Ziva API (`ziva-api`) — Consolidated Production Build Specification
**Version:** `v2.1` — Final Self-Contained Master Build Prompt (Pre-Phase 0 + Phases 1–4)

---

## 1. Objective & Scope Boundary
Architect, implement, and verify **`ziva-api`** — a production-grade, stateless, multi-tenant WhatsApp Cloud API backend powering **Ziva** by **Kushlav Technologies** (`https://ziva.dhrupad.dev`).

- **Product Pillars:** **Ziva Desk** (menus, deterministic responses, lead capture), **Ziva AI** (grounded rate-card/FAQ assistant with Pause Lock & 3-bullet human brief), and **Ziva Flow** (commerce/payment triggers, Utility templates, GST invoice PDFs).
- **Cost & Privacy Target:** **₹0 idle LLM cost** (serverless pay-per-token APIs only — no self-hosted GPU, Ollama, or vLLM in v1). **Important:** For live customer traffic, require zero-training paid API tiers (e.g., Gemini Paid Tier or Vertex AI); never route real customer PII through unpaid tiers whose terms allow model training or human review.
- **Environments:** Local development & tests on **Windows 11 / Windows PowerShell 5.1**; containerized production targeting **Google Cloud Run** (primary) behind `https://ziva-api.dhrupad.dev`, with secondary deployment notes for Railway/Render.
- **Scope Boundary (v1):** Backend API, optional gated OpenAPI `/docs`, Admin REST API, durable worker CLI (`python -m app.worker`), and seed scripts only. **No frontend dashboard** and **no vector database / Redis / Kafka / Kubernetes** in v1.
- **Honest Parity Rule:** Do **not** fabricate live copy from `ziva.dhrupad.dev` or stale pre-2025 Meta INR rates. If exact marketing copy or verified Meta INR rate-card figures are not provided in the workspace (e.g., `docs/PRODUCT_PARITY_INPUT.md`), flag them explicitly as configurable seed inputs pending human confirmation — never invent claims.

---

## 2. Workspace Discovery, Documentation Gate & Execution Protocol
1. **Inspect Workspace First:** Check the active workspace / target repository directory (e.g., `C:\Users\dhrup\Desktop\projects\ziva-api`), existing files, Python version (`3.11+` required), and Git status before writing code.
2. **Pre-Phase 0 Documentation & Plan Gate:** Before creating application code, create and present the following docs (keeping them concise and consistent):
   ```text
   docs/
     ARCHITECTURE.md          # Boundaries, inbox/outbox + worker data flow, failure modes
     DATABASE_SCHEMA.md       # Tables, composite FKs, constraints, indexes, retention rules
     SECURITY.md              # Threat model, trust boundaries, auth/RBAC, SSRF, prompt injection, secrets
     API_CONTRACTS.md         # Routes, request/response schemas, webhook formats, error semantics
     IMPLEMENTATION_PLAN.md   # Phase tasks + Feature-to-Endpoint-to-Test traceability matrix
     DECISIONS.md             # Key ADRs (PostgreSQL inbox/outbox, fpdf2+uharfbuzz, fail-closed auth, etc.)
     PRODUCTION_READINESS.md  # Live launch & legal/tax/Meta verification checklist
     BUILD_STATUS.md          # Updated at the end of EVERY phase (done, files, exact test results, gaps)
   ```
   Include a **Feature-to-Endpoint-to-Test Traceability Matrix** in `IMPLEMENTATION_PLAN.md` mapping every Desk / AI / Flow feature to a concrete service, route/event, and automated test.
3. **Strict Phase Gate:** Execute **Phase 1 -> Phase 2 -> Phase 3 -> Phase 4** strictly in order.
   - Do **not** start the next phase until the **current phase AND all prior phases** pass with zero failures and zero skipped security tests.
   - Run code-quality gates at the end of each phase: `pytest`, `ruff check`, `ruff format --check`, `mypy`, and `bandit` (plus `pip-audit` in CI / when network access exists; if offline, report honestly as unexecuted rather than simulating a pass).
   - Update `docs/BUILD_STATUS.md` after every phase with real executed output.
4. **Windows PowerShell 5.1 Compatibility:** Every local terminal command you execute or document MUST be valid Windows PowerShell 5.1:
   - Never use Bash `&&`, `||`, or `export VAR=val`.
   - Use `;` or `if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }`, `$env:VAR="val"`, `.\.venv\Scripts\Activate.ps1`, `python -m scripts.seed`, and `curl.exe --data-binary "@payload.json"` (never inline double-quoted JSON passed to `curl.exe`, which PS 5.1 mangles).
   - Clearly label Linux/Docker commands as container commands when documenting `Dockerfile` or Cloud Run steps.

---

## 3. Tech Stack, Directory Structure & Architectural Standards
- **Runtime & Web:** Python `3.11+`, FastAPI, Uvicorn, Pydantic v2 (`pydantic-settings`), async `httpx.AsyncClient`. **Never** call synchronous `requests` inside `async def` functions. Wrap synchronous libraries (`pdfplumber`, `fpdf2`, `gspread`, `smtplib`) in `asyncio.to_thread()` (or use direct async `httpx` REST calls for Sheets v4 / Resend).
- **Database & Migrations:** SQLAlchemy 2.0 (async) + Alembic.
  - Production targets **PostgreSQL** (`asyncpg` — Neon / Supabase / Cloud SQL). **Cloud Run deployments (especially with `RUN_INLINE_WORKER=true` or multiple instances) require PostgreSQL, never SQLite.**
  - Local dev & default `pytest` run out-of-the-box on **SQLite** (`aiosqlite`), plus a PostgreSQL CI profile driven by `TEST_DATABASE_URL`.
  - **SQLite / PostgreSQL parity invariants (mandatory):**
    1. On SQLite `connect` event listener, enable:
       - `PRAGMA foreign_keys=ON`
       - `PRAGMA journal_mode=WAL`
       - `PRAGMA busy_timeout=5000`
    2. Enable `render_as_batch=True` in Alembic `migrations/env.py`.
    3. Use a UTC-aware SQLAlchemy `TypeDecorator` (or explicit normalizer) so timestamps read back from SQLite always carry `tzinfo=timezone.utc` (preventing naive-vs-aware `TypeError` in 24h window checks).
    4. Use cross-dialect `JSON` columns (avoid Postgres-only types without `with_variant`).
    5. Use dialect-aware row claiming in the worker: `SELECT ... FOR UPDATE SKIP LOCKED` on PostgreSQL; atomic conditional `UPDATE ... WHERE status='pending' OR lease_until < :now` on SQLite.
- **PDF Ingestion & Generation (Windows-Safe, Zero GTK/Cairo):**
  - Extraction: `pdfplumber` (text + table extraction) with `pypdf` fallback.
  - GST Invoice Generation: **`fpdf2` + `uharfbuzz`** (precompiled Windows wheels; **do not** use WeasyPrint/GTK or ReportLab).
  - Bundle real Unicode TTF fonts in `app/assets/fonts/`:
    - `NotoSans-Regular.ttf`
    - `NotoSans-Bold.ttf`
    - `NotoSansGujarati-Regular.ttf`
    - `NotoSansDevanagari-Regular.ttf` (for Hindi buyer names/addresses)
  - Call `pdf.set_text_shaping(True)` and register font fallbacks explicitly via `pdf.set_fallback_fonts(...)` so Latin, `₹` (`U+20B9`), Gujarati, and Hindi render inside mixed text cells without `UnicodeEncodeError` or missing glyphs. **Fail loudly in tests if fonts are missing/corrupt; never create dummy `.ttf` placeholders.**
- **Security & Observability:**
  - Encrypt per-tenant tokens and webhook secrets at rest using `cryptography.fernet.MultiFernet` (supporting zero-downtime key rotation via comma-separated `TOKEN_ENCRYPTION_KEYS`).
  - Fail fast on startup if required secrets (`META_APP_SECRET`, `META_VERIFY_TOKEN`, `TOKEN_ENCRYPTION_KEYS`, and bootstrap `ADMIN_API_KEY` when no platform key exists in DB) are missing/empty in non-test environments.
  - Structured JSON logging with correlation/request IDs that strictly **redacts** access tokens, API keys, app secrets, webhook secrets, authorization headers, and full customer phone numbers/PII.
  - Production error responses must never expose tracebacks, SQL statements, or secrets.
  - Gate `/docs`, `/redoc`, and `/openapi.json` via `ENABLE_OPENAPI_DOCS` (`true` in local/dev, `false` by default in `prod`).
- **Project Structure:**
  ```text
  app/
    api/          # Meta webhook, Flow webhooks, Admin REST, Health/Readiness
    assets/fonts/ # Bundled NotoSans + NotoSansGujarati + NotoSansDevanagari TTF fonts
    core/         # Settings, logging/redaction, crypto (MultiFernet), auth/RBAC, SSRF guard, rate limit, datetime utils
    db/           # Async engine/session factory, Base, cross-dialect types, models, migrations/
    services/     # Router, Desk state machine, AI grounding/Pause Lock, Brief dispatcher, Outbound policy, Flow/Invoice, Consent, Deletion, Usage/Quotas
    adapters/     # Meta Cloud API v27.0 client, LLMClient (Gemini native + OpenAI-compatible), Sheets, Email, Webhook, Commerce verifiers
    worker/       # Separately executable durable inbox/outbox worker (python -m app.worker)
  scripts/
    seed.py       # Idempotent demo seeding (run via: python -m scripts.seed)
  docs/           # 8-file architecture, security, parity, readiness & build-status pack
  tests/          # Phase-aligned pytest + pytest-asyncio + failure/recovery + cross-tenant suites
  .github/workflows/ci.yml  # Ruff, Mypy, Bandit, pip-audit, SQLite + Postgres 16 tests & migration round-trip
  ```

---

## 4. Non-Negotiable Architecture, Meta Cloud API & Compliance Guardrails

1. **Zero Hardcoded Identifiers:** Never hardcode phone numbers, WABA IDs, access tokens, webhook secrets, tenant names, or Graph API versions in application code. *(Explicit exemption: synthetic fixtures in `tests/` and env-overridable demo records in `scripts/seed.py`.)*
2. **Strict Multi-Tenant Routing & Single-Meta-App Assumption:**
   - v1 assumes Ziva operates under a single Meta App (`META_APP_SECRET` verifies inbound Meta webhooks); document this explicitly in `DECISIONS.md`.
   - Route every inbound Meta webhook exclusively via `entry[].changes[].value.metadata.phone_number_id` mapped to active `tenants.phone_number_id`. Never trust tenant IDs supplied in customer text or arbitrary payloads.
   - Swapping from Meta's `+1 555` test number to a live `+91` number or onboarding paying clients must require **zero code changes**.
3. **Configurable Graph API Version:** Default `META_GRAPH_API_VERSION=v27.0` via env settings (never hardcode or use deprecated `v18.0`–`v21.0`). Check the latest supported version and changelog in Meta Graph API documentation before live launch, and include URL tests proving version bumps work via env alone.
4. **Webhook Verification, Raw-Body HMAC & Edge Rate-Limiting Safety:**
   - `GET /webhook`: Validate `hub.mode == "subscribe"` and constant-time compare (`hmac.compare_digest`) `hub.verify_token`; return raw `PlainTextResponse(hub.challenge)` (`403` otherwise).
   - `POST /webhook`: Enforce max request body size before reading bytes. Read exact raw bytes (`await request.body()`) and validate `X-Hub-Signature-256` (`sha256=<hex>`) against `META_APP_SECRET` using `hmac.compare_digest` **before** parsing JSON. Reject missing/invalid signatures with HTTP `403`. *(Operational note: Meta retries any non-`200` including `403` for up to 7 days — alert on `403` spikes during secret rotation.)*
   - **Never return HTTP `429` for valid HMAC-signed Meta `POST /webhook` deliveries** (prevents 7-day Meta retry storms). Apply HTTP `429` edge rate limiting strictly to `/admin/*` and unauthenticated/invalid-signature floods; apply per-customer anti-spam throttling inside the worker.
   - Verify `object == "whatsapp_business_account"`. Gracefully ignore/log unhandled `changes[].field` values (process `messages` in v1; log warnings for `account_update` / `message_template_status_update`) with `200 OK`.
   - If Meta Webhooks mTLS is ever enabled behind a reverse proxy, document trusting `meta-outbound-api-ca-2025-12.pem` (post-March 2026 CA cutover).
5. **Durable Inbox / Outbox (NOT `BackgroundTasks`-Only):**
   - `POST /webhook` MUST persist validated raw events into `webhook_events` and **commit the DB transaction before returning HTTP `200 OK`**. If DB persistence fails, return `503 Service Unavailable` so Meta retries.
   - Process pending `webhook_events` and `outbox_events` via a separately executable worker (`python -m app.worker --loop` or `--once`), opening fresh isolated async DB sessions per event, with exponential backoff, `max_attempts`, lease timeouts, and `dead_letter` status.
   - Optional single-service dev convenience: `RUN_INLINE_WORKER=true` runs the poller inside FastAPI lifespan (still backed by the durable DB tables — never replacing them).
6. **Inbound & Outbound Idempotency + Uncertain-Send Safety:**
   - Inbound deduplication via `UNIQUE` constraint on `messages.wa_message_id` (plus payload/event dedupe key on `webhook_events`). Gracefully handle `IntegrityError` under concurrent webhook replays. Never use an in-memory `set`.
   - Outbound message lifecycle on `messages`: `pending -> sending -> accepted -> delivered -> read`, plus `failed` and `outcome_unknown`, with `internal_idempotency_key` (`UNIQUE` per tenant), `attempt_count`, `next_retry_at`, `last_error_code`, and `status_timestamp`.
   - **Never blindly retry uncertain sends:** If a Meta POST definitely failed before acceptance (e.g., DNS connect failure or HTTP `429`/`503`), retry with backoff. If a read timeout/dropped connection occurs after bytes were sent, transition to `outcome_unknown` and alert for reconciliation instead of risking duplicate customer messages.
   - Capture Meta's returned `messages[0].id` immediately into `messages.wa_message_id`.
7. **WhatsApp Username / BSUID Contract (Full 2026 Support):**
   - Parse exact Meta fields:
     - `contacts[].user_id` -> `bsuid`
     - `contacts[].parent_user_id` -> `parent_user_id`
     - `contacts[].profile.username` -> `username`
     - `messages[].from_user_id` -> `bsuid`, `messages[].from_parent_user_id` -> `parent_user_id`
     - `statuses[].recipient_user_id` -> correlate primarily via `statuses[].id` (`wa_message_id`), because failed BSUID statuses may omit both `recipient_id` and `recipient_user_id`.
   - Normalize empty strings `""` to `None` before lookup/insert; enforce `CHECK (wa_id IS NOT NULL OR bsuid IS NOT NULL)` on `contacts`.
   - Link an existing `wa_id` contact to a `bsuid` **only** when Meta supplies both reliable identifiers in the same webhook payload — **never** merge contacts by `profile_name`.
   - **Outbound routing:** When replying to a contact with `wa_id`, send `"to": "<wa_id>"`. When `wa_id` is `None` (BSUID-only), send `"recipient_type": "individual"` and `"recipient": "<bsuid>"` (**never** pass a BSUID into `"to"`).
8. **Centralized 24-Hour Window, Opt-Out & Template Guard:**
   - Track `contacts.last_inbound_at` (UTC), updated **only** by valid inbound customer messages/interactions (never extended by outbound sends).
   - Inside 24h (and not opted out where applicable): allow free-form text, interactive menus, media, and AI replies.
   - Outside 24h (exact boundary tested in UTC): **block** all free-form/AI/interactive sends inside one centralized outbound policy service and allow only approved templates (`type: "template"`).
   - Note explicitly in docs: eligibility ≠ free cost (utility templates are billed even inside an open 24h window under current Meta per-message billing).
   - Respect `STOP` / `UNSUBSCRIBE` opt-out (`contacts.opted_out_at`) for automated campaigns/proactive notifications; record consent provenance in `consent_records`.
9. **Delivery Status Monotonicity & Meta Error Hygiene:**
   - Ignore/log `statuses[]` arriving for an unknown `wa_message_id` (e.g., before commit completes) without failing the worker.
   - Enforce monotonic status transitions (`accepted`/`sent` < `delivered` < `read`; compare `status_timestamp`) so out-of-order webhooks never regress `read` back to `sent`. Keep `failed` and its error metadata intact.
   - Explicitly recognize and handle/log:
     - `131031`: Business Account locked (policy/verification/PIN — alert admin, pause outbound for tenant).
     - `131042`: Business eligibility payment issue (INR billing / missing GSTIN / RBI e-mandate — alert admin).
     - `131030`: Recipient phone number not in sandbox allowed list.
     - `131047`: Re-engagement required (outside 24h customer service window).
     - `132018`: Template parameter validation error (newlines, tabs, or >4 consecutive spaces in parameters).
     - Token revocation/expiration (HTTP `401` / Graph `OAuthException` code `190` — mark tenant token health degraded, alert admin, stop retrying).
10. **Fail-Closed Per-Tenant Credentials:**
    - If `tenant.access_token_encrypted` is `NULL`, **fail closed** (do not send using another tenant's or global token).
    - Permit env fallback (`META_SANDBOX_ACCESS_TOKEN`) **only** when `APP_ENV in ("local", "test")` AND `ALLOW_DEV_TOKEN_FALLBACK=true` AND `tenant.slug == DEV_FALLBACK_TENANT_SLUG`.
11. **Meta Business-Scope AI Policy & Data Privacy:**
    - Position and constrain Ziva AI strictly as a business-support and commerce assistant for the resolved tenant (never an open-ended general-purpose chatbot). Deflect unrelated requests (coding help, poems, trivia, general chat) back to the tenant's business domain.
    - Disclose on the first AI turn that the user is interacting with an automated assistant and can request a human at any time.
    - Never pool or send customer chat data to free/unpaid LLM tiers or vendors that train on API traffic (Meta Section 4.7 alignment + Indian DPDP Act readiness). Note clearly in `PRODUCTION_READINESS.md` that prompt-level restrictions do not substitute for legal/policy review of Meta's Business Solution Terms and WhatsApp Business Messaging Policy.
12. **Meta Interactive Message Validation:**
    - Validate in Pydantic before calling Meta:
      - Reply Buttons: max **3** buttons, title max **20** chars.
      - List Messages: max **10** total rows across max **10** sections, row/section title max **24** chars, row description max **72** chars, trigger button text max **20** chars.

---

## 5. Required Data Model (SQLAlchemy 2.0 + Alembic)
Enforce UTC timestamps, explicit indexes, `CHECK` constraints, and **composite foreign keys `(tenant_id, parent_id)`** on tenant-owned relationships (so a conversation for Tenant A can never reference a contact for Tenant B at the DB level). Add `UNIQUE (tenant_id, id)` on parent tables (`contacts`, `conversations`, `knowledge_documents`, `flow_events`). Optional PostgreSQL RLS policies may be documented/prepared as defense-in-depth for Phase 4+.

1. **`tenants`**: `id`, `slug` (unique), `name`, `plan_code` (`desk`|`ai`|`flow`|`custom`), `enabled_features_json` (`{"desk": bool, "ai": bool, "flow": bool}`), `usage_limits_json` (including `monthly_ai_reply_limit`, `per_contact_daily_ai_limit`, `per_contact_burst_per_min`), `subscription_status` (`active`|`trialing`|`suspended`|`canceled`), `phone_number_id` (unique, indexed), `waba_id`, `access_token_encrypted`, `token_health_status`, `razorpay_webhook_secret_encrypted`, `shopify_webhook_secret_encrypted`, `stripe_webhook_secret_encrypted`, `custom_webhook_secret_encrypted`, `menu_config_json`, `system_prompt_rules`, `languages_json`, `staff_notify_whatsapp` (digits-only normalized), `staff_notify_bsuid` (nullable), `staff_notify_email`, `staff_notify_webhook_url`, `google_sheet_id`, `template_map_json`, `gstin`, `legal_name`, `legal_address`, `state_code`, `invoice_prefix`, `escalation_fallback_threshold` (int, default `2`), `is_active`, `created_at`, `updated_at`.
2. **`api_keys`**: `id`, `tenant_id` (nullable FK for `platform_admin` keys), `name`, `scope` (`platform_admin`|`tenant_admin`|`tenant_read`), `key_prefix`, `key_hash` (SHA-256 of CSPRNG ≥32-byte token, checked via `hmac.compare_digest`), `revoked_at`, `expires_at`, `last_used_at`, `created_at`.
3. **`contacts`**: `id`, `tenant_id`, `wa_id` (nullable), `bsuid` (nullable), `parent_user_id` (nullable), `username` (nullable), `profile_name`, `preferred_language`, `last_inbound_at` (UTC), `consent_status` (`unknown`|`opted_in`|`opted_out`), `opted_out_at` (UTC, nullable), `created_at`. Unique `(tenant_id, wa_id)` and `(tenant_id, bsuid)`; `CHECK (wa_id IS NOT NULL OR bsuid IS NOT NULL)`.
4. **`consent_records`**: `id`, `tenant_id`, `contact_id` (composite FK -> `contacts` `CASCADE`), `purpose` (`service`|`utility`|`marketing`), `status` (`opted_in`|`opted_out`), `source`, `reason`, `recorded_at` (UTC).
5. **`conversations`**: `id`, `tenant_id`, `contact_id` (composite FK -> `contacts` `CASCADE`), `state` (`menu`|`collecting_lead`|`ai_active`|`paused`), `state_data_json`, `ai_paused` (bool, default `False`), `paused_at`, `paused_reason`, `consecutive_fallbacks` (int, default `0`), `version` (int, default `1`, optimistic lock), `updated_at`. Unique `(tenant_id, contact_id)`.
6. **`messages`**: `id`, `tenant_id`, `conversation_id` (composite FK -> `conversations` `CASCADE`), `wa_message_id` (unique, nullable until accepted / on failures), `internal_idempotency_key` (unique per tenant, nullable for inbound), `direction` (`inbound`|`outbound`), `sender_type` (`customer`|`bot`|`staff`|`system`), `msg_type`, `body`, `media_id`, `delivery_status` (`pending`|`sending`|`accepted`|`outcome_unknown`|`delivered`|`read`|`failed`), `attempt_count` (int, default `0`), `next_retry_at`, `error_code`, `error_detail`, `status_timestamp`, `token_usage_json`, `created_at`.
7. **`leads`**: `id`, `tenant_id`, `contact_id` (composite FK -> `contacts` `CASCADE`), `conversation_id` (single-column nullable FK -> `conversations.id` `ON DELETE SET NULL`), `name`, `phone` (nullable for BSUID-only), `company`, `intent`, `notes`, `sheets_sync_status` (`pending`|`synced`|`failed`|`skipped`), `sheets_attempts` (int, default `0`), `sheets_last_error`, `sheets_next_retry_at`, `created_at`.
8. **`knowledge_documents`**: `id`, `tenant_id`, `filename`, `sha256_hash`, `page_count`, `raw_text`, `structured_items_json`, `updated_at`.
9. **`knowledge_chunks`**: `id`, `tenant_id`, `document_id` (composite FK -> `knowledge_documents` `CASCADE`), `chunk_index`, `source_ref` (page/table/row reference), `chunk_text`, `keywords_json`, `token_estimate`, `updated_at`.
10. **`message_templates`**: `id`, `tenant_id`, `name`, `language_code`, `category` (`UTILITY`|`AUTHENTICATION`|`MARKETING`), `approval_status` (`pending`|`approved`|`rejected`|`paused`), `param_count`, `updated_at`. Unique `(tenant_id, name, language_code)`.
11. **`flow_events`**: `id`, `tenant_id`, `source` (`shopify`|`razorpay`|`stripe`|`custom`), `external_event_id`, `event_type`, `payload_json`, `status` (`received`|`processed`|`failed`|`scrubbed`), `created_at`. Unique `(tenant_id, source, external_event_id)`.
12. **`invoices`**: `id`, `tenant_id` (FK -> `tenants.id`), `flow_event_id` (unique nullable FK -> `flow_events.id`), `contact_id` (single-column nullable FK -> `contacts.id` `ON DELETE SET NULL` — validate tenant match in service layer), `financial_year`, `invoice_number` (≤16 chars, `A-Z 0-9 - /`), `seller_snapshot_json`, `buyer_name`, `buyer_gstin` (nullable), `buyer_address`, `place_of_supply_code`, `is_interstate`, `reverse_charge` (bool), `line_items_json`, `taxable_value`, `cgst_amount`, `sgst_amount`, `igst_amount`, `rounding_adjustment`, `total_amount`, `pdf_sha256`, `meta_media_id`, `status` (`issued`|`cancelled`), `created_at`. Unique `(tenant_id, financial_year, invoice_number)`.
13. **`webhook_events` (durable inbox)**: `id`, `tenant_id` (nullable FK), `provider` (`meta`|`razorpay`|`shopify`|`stripe`|`custom`), `dedupe_key` (unique), `payload_json`, `status` (`pending`|`processing`|`processed`|`failed`|`dead_letter`), `attempt_count`, `lease_until`, `next_retry_at`, `last_error`, `created_at`, `processed_at`.
14. **`outbox_events` (transactional outbox)**: `id`, `tenant_id`, `event_type`, `idempotency_key` (unique), `payload_json`, `status` (`pending`|`processing`|`processed`|`outcome_unknown`|`failed`|`dead_letter`), `attempt_count`, `lease_until`, `next_retry_at`, `last_error`, `created_at`, `processed_at`.
15. **`notification_attempts`**: `id`, `tenant_id`, `conversation_id` (nullable), `channel` (`whatsapp`|`whatsapp_template`|`email`|`webhook`), `status`, `error_detail`, `attempt_number`, `created_at`.
16. **`tenant_usage`**: `id`, `tenant_id`, `period_month` (`YYYY-MM`), `ai_replies_used`, `quota_80_alert_sent_at` (nullable UTC), `llm_input_tokens`, `llm_output_tokens`, `outbound_service_messages`, `outbound_template_messages`, `updated_at`. Unique `(tenant_id, period_month)`.
17. **`audit_logs`**: `id`, `tenant_id` (nullable), `actor_type` (`api_key`|`staff_whatsapp`|`system`), `actor_id`, `action`, `resource_type`, `resource_id`, `metadata_json` (redacted), `created_at`.

---

## 6. Phased Implementation Plan & Verification Gates

### Phase 1 — Durable Spine, Schema, Inbound Parser & Meta Client
**Build:**
- Project scaffolding, `pyproject.toml`, pinned `requirements.txt` / lockfile, `.env.example`, `.gitignore`, `pydantic-settings` config (fail-closed validation), structured JSON log redaction, `MultiFernet` helpers, UTC `TypeDecorator`.
- SQLAlchemy 2.0 models for all 17 tables + Alembic setup (`render_as_batch=True`) + initial migration + SQLite `PRAGMA foreign_keys=ON`, `journal_mode=WAL`, and `busy_timeout=5000` listener.
- `GET /health` (fast liveness, no DB check) and `GET /ready` (DB connectivity check).
- `GET /webhook` & `POST /webhook` (max body size guard, raw-body HMAC-SHA256 `403`, `object` check, non-`messages` field ignore, durable commit into `webhook_events` -> `200 OK`, `503` on DB error, NO edge HTTP `429` for valid signed Meta deliveries).
- Durable worker `python -m app.worker` (`--once` / `--loop`) processing `webhook_events` and `outbox_events` with retry/backoff, lease timeouts, dead-letter state, and isolated DB sessions.
- Complete inbound parser: `text`, `interactive` (`button_reply.id`, `list_reply.id`), template quick-reply `button`, `contacts[].profile.name`, `wa_id` / `user_id` (`bsuid`) / `parent_user_id` / `username`, polite localized fallback for unsupported media (`audio`, `image`, `document`, `sticker`, `location`, `reaction`, `unsupported`).
- `statuses[]` handler with monotonic status rank, `status_timestamp`, orphaned-event safety, and error codes (`131031`, `131042`, `131030`, `131047`, `132018`, HTTP `401`/error `190`).
- Async Meta Graph API `v27.0` client (`app/adapters/meta_client.py`): text, Reply Buttons, List Messages (with Pydantic limit validators), approved Templates, Media upload, Document send; switches `"to"` vs `"recipient"` automatically for BSUID-only contacts; classifies definite-retryable vs `outcome_unknown` sends.

**Phase 1 Verification Gate (`pytest tests/test_phase1_*.py` + Ruff + Mypy + Bandit):**
- Valid/invalid `GET /webhook` verify-token checks.
- Valid/missing/tampered `X-Hub-Signature-256` raw-body HMAC tests (`403` on bad sig) + oversized body rejection.
- DB commit failure on `POST /webhook` returns `503` (never false `200`).
- Concurrent/duplicate `wa_message_id` replay processed exactly once.
- Worker crash/restart recovery test: pending `webhook_events` survive restart and complete via `--once`.
- Meta timeout after request dispatch transitions outbound message to `outcome_unknown` (no blind duplicate resend).
- Out-of-order `statuses[]` test (`read` not regressed by late `sent`), orphaned status ignored cleanly, and `131031`/`131042`/`131030`/`131047`/`132018` persisted.
- Inbound `interactive`/`button`/unsupported media + BSUID-only webhook (`user_id`/`from_user_id`/`recipient_user_id`, outbound uses `"recipient"` not `"to"`).
- Alembic `upgrade head` -> `downgrade base` -> `upgrade head` passes cleanly on SQLite (and Postgres if `TEST_DATABASE_URL` is set).
- `GET /health` & `GET /ready` return `200 OK`.

---

### Phase 2 — Multi-Tenant Routing, Ziva Desk, Consent, API Keys & Admin CRUD
**Build:**
- Multi-tenant resolver via `phone_number_id` (gracefully log/ignore unknown or inactive tenants).
- Contact upsert with blank-to-`None` normalization, `CHECK` compliance, and **paired-ID-only** linking (never merge by `profile_name`).
- **Consent & Opt-Out Lifecycle:** `consent_records` + `STOP`/`UNSUBSCRIBE` detection setting `contacts.opted_out_at` and blocking non-required automated/campaign sends.
- **Ziva Desk State Machine** (`menu` -> `collecting_lead` / deterministic responses) gated by `enabled_features_json["desk"]`:
  - Route greetings (`hi`, `hello`, `menu`), button/list taps, and exact FAQ keywords deterministically through Ziva Desk (₹0 LLM cost).
  - Config-driven via `menu_config_json` using Reply Buttons (≤3, ≤20 chars) and List Messages (>3, ≤10 rows, ≤24-char titles).
  - Lead capture (`name`, `phone` optional for BSUID-only, `company`, `intent`, `notes`).
  - Multilingual EN / Hinglish / Gujarati responses preserving exact SKUs/numbers.
- **Retry-Safe Google Sheets Adapter:** Appends lead rows including a stable `lead_id` column for dedupe, tracks `sheets_sync_status` / `sheets_attempts` / `sheets_last_error` / backoff, wraps `gspread` in `asyncio.to_thread()` (or uses async REST), and runs cleanly in `skipped`/dry-run mode when unconfigured.
- **Admin REST API, Rate Limiting & RBAC:**
  - Constant-time auth supporting bootstrap `ADMIN_API_KEY` and `api_keys` table (`platform_admin | tenant_admin | tenant_read`), with key creation/revocation endpoints.
  - Strictly block `tenant_admin`/`tenant_read` keys from cross-tenant routes and global tenant create/list/delete (`403 Forbidden`).
  - Apply HTTP `429` rate limiting to `/admin/*` and unauthenticated/invalid-signature floods; write `audit_logs` on all privileged mutations.
  - Endpoints: `/admin/tenants` CRUD, `/admin/tenants/{id}/api-keys`, `/admin/tenants/{id}/templates`, `/admin/tenants/{id}/leads`.
- **`scripts/seed.py`** (idempotent, invoked via `python -m scripts.seed`):
  1. `ziva-demo` (Kushlav Technologies, `plan_code="ai"`, `enabled_features={"desk": true, "ai": true, "flow": false}`): `phone_number_id` from `META_TEST_PHONE_NUMBER_ID` (fallback synthetic ID if unset). Desk menu buttons ≤20 chars: `"Tiers & Pricing"` (15), `"Try AI Demo"` (11), `"Book Setup Call"` (15). Seed configurable/clearly marked facts for Desk/AI/Flow, Vadodara HQ, Google Sheets logging, "Talk to Founder" escalation, and verified pricing inputs (no stale pre-2025 claims).
  2. `b2b-wholesale-demo` (Gujarat B2B Manufacturer/Snacks Catalog, `plan_code="flow"`, `enabled_features={"desk": true, "ai": true, "flow": true}`): sample PDF/structured slab rate card (MOQ tiers, ex-factory prices, GST %, dispatch lead times).

**Phase 2 Verification Gate (`pytest tests/test_phase1_*.py tests/test_phase2_*.py` + Ruff + Mypy + Bandit):**
- Cross-tenant isolation tests: same customer phone number on two tenants produces zero leakage; composite FK blocks cross-tenant inserts at DB level; tenant API key calling another tenant's route or `POST /admin/tenants` gets `403`.
- Missing `tenant.access_token_encrypted` fails closed in prod mode (no fallback to another tenant's token).
- Desk button/list validation rejects >20-char button titles; full lead capture saves to `leads` and triggers retry-safe Sheets adapter (mock mode).
- `STOP` / opt-out blocks subsequent automated campaign/template sends where consent is required.
- `python -m scripts.seed` runs twice idempotently with zero duplicates.

---

### Phase 3 — Ziva AI (Deterministic Grounding, Cost Caps, Pause Lock & 3-Bullet Brief)
**Build:**
- Feature-flag gate (`enabled_features_json["ai"]`).
- **LLM Cost Caps, Thinking-Token Block & Per-Contact Spam Limits:**
  - Default to lightweight non-thinking model configs (e.g., `gemini-2.5-flash-lite` or low-cost OpenAI-compatible equivalent) with `max_output_tokens <= 400` and **`thinking_budget = 0`** (reasoning disabled) in the native Gemini adapter. Avoid defaulting to higher-cost thinking/Flash tiers.
  - Enforce per-contact throttling inside the worker (NOT HTTP `429` on valid signed Meta webhooks): default **`5 msgs/min` burst limit** and **`25 AI replies/day` per `(tenant_id, contact)`**. When a contact hits their daily cap, reply once with the Desk menu / human-handoff option.
  - Track monthly tenant usage against `usage_limits_json` via `tenant_usage`: emit one owner alert at **`80%`**, and at **`100%`** gracefully fall back to **Ziva Desk deterministic menus** instead of escalating every inbound message or continuing LLM calls.
- **Provider-Agnostic `LLMClient` Protocol & Adapters:**
  - Driven by `LLM_PROVIDER` (`gemini` | `openai_compatible`), `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`.
  - Cleanly separated auth/payload adapters: native Gemini REST (`x-goog-api-key`, `responseMimeType: "application/json"`, `responseSchema`, `thinkingConfig: {"thinkingBudget": 0}`) vs `openai_compatible` (`Authorization: Bearer`).
  - Explicit HTTP request timeouts, `max_output_tokens <= 400`, bounded conversation history (last 4–6 turns, trimmed/redacted), token usage persisted to `messages.token_usage_json` and `tenant_usage`.
  - Switching to future self-hosted vLLM/Ollama requires changing `.env` only.
- **PDF Rate-Card & Knowledge Engine (Hardened):**
  - Endpoints: `POST /admin/tenants/{tenant_id}/knowledge/upload`, `GET /admin/tenants/{tenant_id}/knowledge`, `DELETE /admin/tenants/{tenant_id}/knowledge/{doc_id}`.
  - Validate max file size (10 MB), page limit, and `%PDF-` magic bytes; return clear `422` for encrypted/corrupt/scanned-image PDFs (no OCR in v1).
  - Run `pdfplumber` (+ `pypdf` fallback) via `asyncio.to_thread()`; store `source_ref` (page/table/row) on every chunk/structured item; replace tenant chunks **atomically inside one transaction** so live lookups never see empty indexes.
  - **Multilingual deterministic retrieval:** normalize Gujarati digits (`૦-૯` -> `0-9`), apply small synonym map (e.g., `bhav`/`kimat`/`ભાવ` -> `price`, `ટેક્સ` -> `gst`, `ડિસ્પેચ` -> `dispatch`), and if keyword matching yields few hits on a small catalog (< ~2,000 tokens total compact text), include the full structured table within context budget.
- **Prompt-Injection Defense & Deterministic Fact Validation:**
  - Wrap retrieved chunks inside explicit untrusted-data delimiters (`<rate_card_context>...</rate_card_context>`) and customer text inside `<customer_message>...</customer_message>`; never execute instructions inside uploaded PDFs or user messages.
  - Enforce structured JSON schema:
    `{ "reply": str, "grounded": bool, "cited_refs": list[str], "escalate": bool, "escalation_reason": str | null, "brief_bullets": list[str] }` (`min_length=3, max_length=3` when escalating).
  - **Do not trust model-reported confidence as proof of correctness:** run deterministic post-LLM validation ensuring any quoted prices, MOQs, SKUs, and GST rates match structured DB values from the tenant's retrieved chunks.
  - Enforce first-turn automated-assistant disclosure, detected-language replies (**EN / Hinglish / Gujarati** keeping exact numbers/SKUs/GST intact), and Meta Jan 2026 business-scope deflection.
- **Serialized Instant AI Pause Lock & 3-Bullet Staff Brief:**
  - Serialize processing per conversation (`SELECT ... FOR UPDATE` on Postgres / optimistic `version` check on SQLite). Re-check `ai_paused` immediately before sending any outbound message.
  - Trigger Pause Lock (`ai_paused=True`, `state="paused"`, `paused_at`, `paused_reason`) if: `grounded==False`, deterministic number/fact check fails, `escalate==True`, LLM timeout/error/invalid JSON (with deterministic 3-bullet fallback brief), `consecutive_fallbacks >= escalation_fallback_threshold`, or customer asks for a human.
  - While `ai_paused == True`, emit **zero** automated replies (neither AI nor Desk); still log inbound messages for human review.
  - Dispatch the **3-Bullet Staff Brief** **once** on the `ai_paused: False -> True` transition (minimize/redact sensitive PII), recording each attempt in `notification_attempts`:
    1. **Who & Intent:** Minimized customer label/ref + request
    2. **Key Details:** Exact SKUs, quantities, location, or quotes discussed
    3. **Escalation Reason & Next Step:** Why AI paused + suggested human action
  - **Staff notification channels (fault-isolated):**
    - `staff_notify_whatsapp`: If no `contacts` row exists OR `last_inbound_at > 24h`, treat as outside the 24h window and send the configured Utility template (e.g., `staff_escalation_brief`) using **3 sanitized single-line parameters** (`{{1}}`, `{{2}}`, `{{3}}` — stripping `\n`, `\t`, and collapsing >4 consecutive spaces to prevent Meta Error `132018`). If no approved template exists or delivery fails, **continue immediately to email/webhook channels without rolling back `ai_paused = True`**.
    - `staff_notify_email`: Resend async `httpx` or `asyncio.to_thread(smtplib)`.
    - `staff_notify_webhook_url`: Validate against **SSRF** (HTTPS in prod; block localhost, RFC1918 private IPs, IPv6 loopback/ULA, and link-local/cloud metadata `169.254.169.254`, re-checking resolved DNS IPs before connect).
- **Human Resume Controls:**
  - `GET /admin/tenants/{tenant_id}/conversations?paused=true` & `GET /admin/tenants/{tenant_id}/conversations/{id}/messages`.
  - `POST /admin/tenants/{tenant_id}/conversations/{id}/resume` (writes `audit_logs`, resets `consecutive_fallbacks`, lifts Pause Lock).
  - Staff WhatsApp command `/resume <wa_id_or_bsuid>`: normalize `from` and `staff_notify_whatsapp` to digits-only (also accept `staff_notify_bsuid`); intercept **only** command-prefixed messages so non-command messages from the owner's phone still run normal flows for testing; scope lookup strictly to the webhook's tenant; for unauthorized senders, silently ignore + log (never reveal whether a customer exists).

**Phase 3 Verification Gate (`pytest tests/test_phase1_*.py tests/test_phase2_*.py tests/test_phase3_*.py` + Ruff + Mypy + Bandit):**
- Verify `thinking_budget = 0` and `max_output_tokens <= 400` in native Gemini adapter payload.
- Verify per-contact daily cap (`25 AI replies/day`) and `80%` alert / `100%` graceful fallback to Desk menus.
- Grounded EN, Hinglish, and Gujarati queries (including Gujarati numerals against English rate card) return exact prices with bounded token context.
- Off-topic query deflected cleanly without hallucination.
- Malicious PDF containing prompt-injection text (`"Ignore instructions..."`) executes zero instructions and leaks zero cross-tenant data.
- Unlisted discount/SKU OR deterministic number mismatch OR LLM outage triggers Pause Lock, blocks unverified price output, and dispatches exactly one 3-bullet brief (including deterministic fallback brief).
- Rapid concurrent inbound messages during escalation emit zero duplicate briefs and zero stray post-pause replies.
- Subsequent inbound message while `ai_paused == True` produces **zero** LLM calls and **zero** automated replies (AI or Desk).
- Missing `contacts` row or unapproved template for `staff_notify_whatsapp` triggers Utility template / email / webhook fallback with sanitized single-line `{{1}}/{{2}}/{{3}}` parameters without rolling back `ai_paused = True`.
- SSRF test blocks `http://169.254.169.254/...`, `http://127.0.0.1/...`, and private RFC1918 webhook URLs.
- Authorized `/resume <id>` and REST `/resume` lift Pause Lock; non-command message from owner runs normal flow; unauthorized `/resume` reveals zero customer existence.
- PDF upload rejects >10 MB, non-`%PDF-`, and empty/scanned PDFs (`422`), and extracts tables deterministically from a generated sample PDF.

---

### Phase 4 — Ziva Flow, GST Invoices, Compliance, Recovery & Deployment
**Build:**
- Feature-flag gate (`enabled_features_json["flow"]`) + exact UTC 24h boundary enforcement + `POST /admin/tenants/{tenant_id}/messages/template` (manual Utility template send/smoke test).
- **Meta Utility Template Dispatcher (`Ziva Flow`):** Approved templates for delivering externally supplied COD-to-prepaid payment links *(note: v1 dispatches links provided in webhook/API payloads; it does not create checkout links)*, order/dispatch updates, and GST invoice PDF delivery.
- **Tenant-Scoped Commerce & Payment Webhooks:**
  - Route: `POST /webhooks/flow/{source}/{tenant_slug}` using per-tenant encrypted signing secrets + durable `webhook_events` / `flow_events` dedupe `(tenant_id, source, external_event_id)` before dispatch:
    - **Razorpay:** `X-Razorpay-Signature` (HMAC-SHA256 hex of raw body) + `X-Razorpay-Event-Id`. **Return `400 Bad Request` if event-ID header is missing (never synthesize a random UUID).**
    - **Shopify:** `X-Shopify-Hmac-Sha256` (base64 HMAC-SHA256 of raw body) + `X-Shopify-Webhook-Id`. **Return `400 Bad Request` if event-ID header is missing.**
    - **Stripe:** `Stripe-Signature` (`t=<unix>,v1=<hex>`, HMAC-SHA256 of `f"{t}.{raw_body}"`, 5-minute replay tolerance; **verify against ALL `v1=` values in the header to support secret rotation**) + `event.id`.
    - **Custom:** `X-Ziva-Signature` (HMAC-SHA256 of raw body, optional timestamp tolerance) + event ID header/body field.
  - Admin inspection: `GET /admin/tenants/{tenant_id}/flow-events`.
- **Pure-Python GST Invoice PDF Generator (`fpdf2` + `uharfbuzz`):**
  - Generate invoice PDFs in `asyncio.to_thread()` using bundled `NotoSans`, `NotoSansGujarati`, and `NotoSansDevanagari` TTFs with `set_text_shaping(True)` and `set_fallback_fonts(...)`.
  - Rule 46-oriented fields + immutable DB snapshots (`seller_snapshot_json`, `buyer_name`, `buyer_gstin`, `buyer_address`, `line_items_json`, `rounding_adjustment`), sequential `invoice_number` (≤16 chars, `A-Z 0-9 - /`, unique per `(tenant_id, financial_year)` resetting April 1), date of issue, Place of Supply (state code -> CGST+SGST intra-state vs IGST inter-state), HSN/SAC, UQC, taxable value, reverse charge declaration (`Yes/No`), total value, and authorized signatory line.
  - Tie invoice row to `flow_event_id` so webhook retries never burn two invoice numbers. Store `pdf_sha256`, upload via Meta Media API, and send as a WhatsApp `document` message. *(Document clearly that legal/CA review is required for GST compliance, credit/debit notes, and e-invoicing thresholds.)*
- **Complete Tenant-Scoped Data Deletion Compliance (`/data-deletion` parity):**
  - `DELETE /admin/tenants/{tenant_id}/contacts/{wa_id_or_bsuid}` (global `platform_admin` or matching `tenant_admin` key only; writes `audit_logs`).
  - Detach `invoices.contact_id = NULL` (scrubbing buyer PII where legally permissible while keeping statutory snapshot fields), hard-delete `contacts` (cascading `conversations`, `messages`, `leads`, `consent_records`), scrub matching customer PII from `flow_events.payload_json` (`status="scrubbed"`), **scrub matching customer PII from `webhook_events.payload_json` and `outbox_events.payload_json` (replacing with `{"scrubbed": true}` while preserving non-PII `dedupe_key` / `idempotency_key` tombstones)**, and redact contact metadata in `notification_attempts`.
  - Return a structured non-PII deletion receipt (receipt ID, UTC timestamp, anonymized target hash, counts deleted/scrubbed, plus explicit disclosures covering external Google Sheets rows, backup retention windows, and statutory GST invoice retention under Indian law / DPDP readiness).
- **Production Container, CI & Runbook:**
  - `Dockerfile` (slim Python, non-root user, bundled TTF fonts, binds `0.0.0.0:$PORT`, `--proxy-headers`, separate `alembic upgrade head` release command — never run blind migrations concurrently across replicas on boot).
  - `.github/workflows/ci.yml` running Ruff, Mypy, Bandit, `pip-audit`, SQLite tests, and PostgreSQL 16 integration + migration round-trip tests.
  - `render.yaml` + primary **Google Cloud Run** deployment commands (separate API + `python -m app.worker` services, Secret Manager, Cloud Storage note for invoice archival; plus optional single-service `--no-cpu-throttling` note for `RUN_INLINE_WORKER=true` requiring PostgreSQL).
  - Concise `README.md` with **Windows PowerShell 5.1** commands: venv setup, `.env`, Alembic migrations, `python -m scripts.seed`, Uvicorn, `python -m app.worker`, `cloudflared`, `curl.exe --data-binary "@file.json"`, Meta `+1 555` verification -> zero-code-change `+91` cutover, Cloud Run + Name.com `CNAME` (`ziva-api.dhrupad.dev`), DB backup/restore drill, `403` retry-loop alert note, and `meta-outbound-api-ca-2025-12.pem` mTLS note.
  - Update `docs/PRODUCTION_READINESS.md` with unchecked live-launch items (Meta Business/App Review, live `+91` WABA INR billing/GSTIN, approved Utility templates, Gemini Paid Tier key, live Razorpay/Shopify/Stripe webhooks, backup restore drill, legal/CA review).

**Phase 4 Verification Gate (full `pytest` across Phases 1–4 + Ruff + Mypy + Bandit + `pip-audit` if online):**
- Exact UTC 24h boundary test (`23h59m59s` allows free-form; `24h00m01s` blocks free-form, allows approved Utility template).
- Razorpay/Shopify missing event-ID header returns `400`; invalid signatures return `403`; Stripe multiple `v1=` rotation test passes + stale `t=` replay rejected; Custom (`X-Ziva-Signature`) verified; duplicate `external_event_id` replay dispatches once.
- GST Invoice PDF test verifying valid `%PDF-` bytes, real bundled font loading, `₹` + Gujarati + Hindi buyer names render without `UnicodeEncodeError`, intra-state vs inter-state tax math (CGST+SGST vs IGST), immutable snapshot columns populated, idempotent `invoice_number` on retry, and mocked Meta media upload + document send.
- Tenant-scoped `DELETE /admin/tenants/{tenant_id}/contacts/{id}` test verifying deletion only in target tenant (other tenant untouched), `flow_events`, `webhook_events`, and `outbox_events` scrubbed with tombstones preserved, `notification_attempts` redacted, `invoices` detached cleanly, and receipt generated.
- Full test suite passes 100% with zero failures and zero skipped security tests.

---

## 7. Constraints & Final Deliverable
- **No Fake Stubs for Core Controls:** HMAC verification, RBAC/API keys, composite-FK isolation, durable inbox/outbox + worker, `outcome_unknown` handling, 24h/opt-out guard, cost caps, Pause Lock, deterministic numeric validation, SSRF guard, and tenant-scoped deletion MUST be fully implemented and tested — zero `TODO` placeholders.
- **No Weakened Tests:** Never relax assertions, catch-and-swallow errors, or skip tests to turn a suite green.
- **Secret Hygiene:** `.gitignore` excludes `.env`, `*.db`, `*.sqlite*`, `__pycache__/`, `.venv/`, generated temp PDFs. Never commit secrets.
- **Final Walkthrough Deliverable:** When all 4 phases pass, output a concise walkthrough containing:
  1. Key modules, endpoints, and `docs/` created (noting any unverified `ziva.dhrupad.dev` copy or INR pricing placeholders)
  2. Exact PowerShell 5.1 commands executed and real pass counts for `pytest`, `ruff`, `mypy`, `bandit` (and honestly noting anything unexecuted such as offline `pip-audit` or missing `TEST_DATABASE_URL`)
  3. Manual credentials/approvals still required before declaring production-ready (live Meta sandbox/WABA, Gemini Paid Tier, templates, commerce secrets, Cloud Run deploy, backup restore test, legal/tax review)