# Ziva API (`ziva-api`) — Architecture

## 1. System Overview & Scope Boundary
`ziva-api` is a stateless, multi-tenant FastAPI backend for **Ziva** by **Kushlav Technologies** (`https://ziva.dhrupad.dev`), serving WhatsApp Cloud API workloads across three product pillars:

- **Ziva Desk:** Deterministic greeting/menu routing, Reply Buttons / List Messages, EN/Hinglish/Gujarati responses, lead capture, consent/opt-out lifecycle, and retry-safe Google Sheets export (₹0 LLM cost).
- **Ziva AI:** Grounded rate-card/FAQ assistant backed by SQLite/PostgreSQL keyword+synonym retrieval (no vector DB), strict LLM cost caps (`thinking_budget = 0`, `max_output_tokens <= 400`), prompt-injection isolation, deterministic post-LLM numeric validation, serialized instant Pause Lock, and 3-bullet fault-isolated staff briefs.
- **Ziva Flow:** Tenant-scoped commerce/payment webhook verification (Razorpay, Shopify, Stripe, Custom), centralized 24-hour UTC window & opt-out guard, approved Meta Utility template dispatch, pure-Python GST invoice PDF generation (`fpdf2` + `uharfbuzz`), and tenant-scoped DPDP-ready deletion.

**Explicit v1 Non-Goals:** No frontend dashboard, no vector database, no Redis, no Kafka, no Kubernetes, no self-hosted GPU/Ollama/vLLM, and no checkout-link creation (Flow dispatches externally supplied payment links).

## 2. Trust Boundaries & Deployment Topology
```mermaid
flowchart LR
    Meta["Meta WhatsApp Cloud API (v27.0)"] -->|"GET/POST /webhook (HMAC-SHA256)"| API["ziva-api (FastAPI, Stateless)"]
    Commerce["Razorpay / Shopify / Stripe / Custom"] -->|"POST /webhooks/flow/{source}/{slug}"| API
    Admin["Admin / Operator Clients"] -->|"/admin/* (API Key RBAC + 429 RL)"| API

    API -->|"Commit before 200 OK"| DB[("PostgreSQL (prod) / SQLite WAL (dev)")]
    Worker["app.worker (--loop / --once)"] -->|"Claim lease & fresh session"| DB
    Worker -->|"Outbound Policy + Meta Client"| Meta
    Worker -->|"Paid Zero-Training API"| LLM["LLMClient (Gemini / OpenAI-compatible)"]
    Worker -->|"asyncio.to_thread / httpx"| Sheets["Google Sheets / Email / SSRF-guarded Webhook"]
```

- **Primary Production Target:** Google Cloud Run behind `https://ziva-api.dhrupad.dev` with two Cloud Run services sharing **PostgreSQL** (`asyncpg`): (1) HTTP API (`uvicorn`) and (2) durable worker (`python -m app.worker --loop`), plus Secret Manager. Optional single-service dev convenience uses `RUN_INLINE_WORKER=true` with `--no-cpu-throttling` (PostgreSQL mandatory).
- **Secondary Hosting Target:** Railway / Render (`render.yaml` provided).
- **Local Development:** Windows 11 / Windows PowerShell 5.1 on SQLite (`aiosqlite`) with WAL mode, `foreign_keys=ON`, and `busy_timeout=5000`.

## 3. Durable Inbox / Outbox Data Flow
1. **Webhook Ingress (`POST /webhook`, `POST /webhooks/flow/{source}/{tenant_slug}`):**
   - Enforce max request body size before buffering.
   - Read exact raw bytes (`await request.body()`) and validate provider HMAC signature in constant time (`hmac.compare_digest`) **before** JSON parsing.
   - Never apply HTTP `429` edge rate limits to valid HMAC-signed Meta `POST /webhook` deliveries (prevents 7-day Meta retry storms).
   - Persist event into `webhook_events` (deduped via `dedupe_key`) and **commit before returning `200 OK`**. If DB commit fails, return `503 Service Unavailable` so the provider retries.
2. **Worker Execution (`app/worker/`):**
   - Claims due `webhook_events` and `outbox_events` with dialect-aware locking:
     - PostgreSQL: `SELECT ... FOR UPDATE SKIP LOCKED`
     - SQLite: atomic conditional `UPDATE ... SET status='processing', lease_until=:lease WHERE id=:id AND (status IN ('pending','failed') OR lease_until < :now)`
   - Opens a fresh isolated async SQLAlchemy session per event.
   - Tracks `attempt_count`, exponential backoff `next_retry_at`, lease expiry `lease_until`, and `dead_letter` status once `max_attempts` is exhausted.
3. **Outbound Pipeline & Policy Gate:**
   - All sends pass through `OutboundPolicyService` (tenant credential decryption fail-closed check, tenant token-health pause check, opt-out check, exact UTC 24h window check, approved template check).
   - Creates `messages` row with `internal_idempotency_key` (`UNIQUE (tenant_id, internal_idempotency_key)`), transitions `pending -> sending -> accepted|failed|outcome_unknown`.
   - Captures Meta `messages[0].id` immediately into `messages.wa_message_id`.
4. **Inbound Processing Pipeline (`app/services/inbound_router.py`):**
   - Resolve active tenant exclusively from `entry[].changes[].value.metadata.phone_number_id` (single Meta App v1 assumption).
   - Handle `statuses[]` separately with monotonic rank progression (`accepted`/`sent` < `delivered` < `read`, `failed` preserved, orphaned statuses ignored safely).
   - Upsert contact (blank-to-`None`, paired-ID-only linking of `wa_id` and `bsuid`, never merge by `profile_name`).
   - Intercept staff command `/resume <wa_id_or_bsuid>` only when command-prefixed and sender matches `staff_notify_whatsapp` (digits-only) or `staff_notify_bsuid`; non-command messages from staff follow normal customer flows.
   - Detect `STOP` / `UNSUBSCRIBE` opt-out and record `consent_records`.
   - Update `contacts.last_inbound_at` (UTC) for valid inbound customer interactions only.
   - If `conversation.ai_paused` is `True`, persist message and emit zero automated replies (neither AI nor Desk).
   - Route deterministically to Ziva Desk when applicable (greetings, button/list taps, exact FAQ keywords, active `collecting_lead` state, unsupported media fallback, AI disabled, monthly quota 100% reached, or per-contact daily AI cap hit).
   - Otherwise enforce per-contact burst/daily limits and monthly tenant AI quota, invoke `ZivaAIService` with serialized conversation locking, verify numeric facts deterministically, and either send grounded reply or trip Pause Lock + enqueue fault-isolated 3-bullet staff brief.

## 4. Failure Modes & Mitigations
| Failure Mode | Mitigation |
| --- | --- |
| DB unavailable during `POST /webhook` | Return `503 Service Unavailable`; Meta retries without silent event loss. |
| Worker crash mid-event | Lease expires (`lease_until < now`); next worker run reclaims and finishes event safely via idempotency keys. |
| Duplicate/concurrent Meta webhook replay | `webhook_events.dedupe_key` + `messages.wa_message_id` `UNIQUE` constraints + `IntegrityError` handling. |
| Read timeout / dropped connection after Meta POST bytes sent | Classify as `outcome_unknown` (never blind retry) and emit alert/log for reconciliation. |
| DNS failure / connect error / HTTP `429` or `503` before acceptance | Definite pre-acceptance failure -> exponential backoff retry. |
| Meta error `190` / HTTP `401` | Mark `tenants.token_health_status = "degraded"`, stop retrying, alert admin. |
| Meta errors `131031` / `131042` | Pause outbound for tenant (`131031`) / alert admin on account lock or INR billing/GSTIN issue. |
| Meta error `132018` | Sanitize template parameters (strip `\n`, `\t`, collapse >4 consecutive spaces) before dispatch. |
| LLM outage / timeout / malformed JSON / unverified price | Trip Pause Lock (`ai_paused=True`), suppress unverified reply, dispatch deterministic 3-bullet brief once. |
| Staff WhatsApp brief unapproved or >24h | Fall back to configured Utility template (`staff_escalation_brief`), then email, then SSRF-checked webhook without rolling back `ai_paused=True`. |
| Unverified marketing copy / Meta INR rates | Seed data clearly marked as configurable placeholder pending human confirmation (`PRODUCT_PARITY_INPUT.md` absent in workspace). |
