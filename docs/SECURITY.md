# Ziva API (`ziva-api`) — Security Model & Threat Controls

## 1. Trust Boundaries
1. **Meta Webhook Ingress (`GET/POST /webhook`):** Untrusted public internet. Protected by max body size guard (`MAX_WEBHOOK_BODY_BYTES`), raw-body HMAC-SHA256 (`X-Hub-Signature-256` against `META_APP_SECRET` via `hmac.compare_digest`), `object == "whatsapp_business_account"`, and strict JSON validation **after** HMAC passes. Valid signed Meta deliveries are **never** throttled with HTTP `429`.
2. **Commerce / Payment Webhook Ingress (`POST /webhooks/flow/{source}/{tenant_slug}`):** Untrusted public internet. Protected by per-tenant encrypted signing secrets, provider-specific raw-body HMAC verification, required event-ID headers (`400` when missing for Razorpay/Shopify), Stripe multi-`v1=` rotation check + 5-minute `t=` replay window, and durable deduplication before dispatch.
3. **Admin REST API (`/admin/*`):** Authenticated API keys (`Authorization: Bearer <key>` or `X-API-Key: <key>`), constant-time hash comparison (`hmac.compare_digest`), strict RBAC (`platform_admin` | `tenant_admin` | `tenant_read`), HTTP `429` rate limiting on `/admin/*` and unauthenticated/invalid-signature floods, and redacted `audit_logs` for every mutation.
4. **External Egress (`staff_notify_webhook_url`, Meta, LLM, Sheets, Email):** Outbound webhook URLs pass SSRF validation (HTTPS required in prod; reject localhost, loopback, RFC1918 private IPs, IPv6 loopback/ULA, link-local, and cloud metadata `169.254.169.254`, re-checking DNS resolution immediately before connecting).
5. **Untrusted Content (Customer Messages & Uploaded PDFs):** Treated strictly as untrusted data inside `<rate_card_context>` and `<customer_message>` delimiters. Prompt instructions inside PDFs or customer texts are never executed.

## 2. Secrets, Encryption & Key Rotation
- **Fail-Fast Startup Validation:** In non-test environments (`APP_ENV not in ("test",)`), refuse to boot if `META_APP_SECRET`, `META_VERIFY_TOKEN`, or `TOKEN_ENCRYPTION_KEYS` are missing/empty; require bootstrap `ADMIN_API_KEY` when no active `platform_admin` key exists in DB.
- **At-Rest Encryption (`MultiFernet`):** Comma-separated Fernet keys in `TOKEN_ENCRYPTION_KEYS` encrypt per-tenant Meta access tokens and commerce webhook secrets (`razorpay`, `shopify`, `stripe`, `custom`). First key encrypts new writes; all keys decrypt during zero-downtime rotation.
- **Fail-Closed Per-Tenant Credentials:** Missing `tenant.access_token_encrypted` fails closed (never borrows another tenant's token or global prod token). Env fallback (`META_SANDBOX_ACCESS_TOKEN`) is permitted **only** when `APP_ENV in ("local", "test")`, `ALLOW_DEV_TOKEN_FALLBACK=true`, and `tenant.slug == DEV_FALLBACK_TENANT_SLUG`.
- **API Key Storage:** CSPRNG ≥32-byte tokens generated with `secrets.token_urlsafe(32)`; only `key_prefix` and SHA-256 `key_hash` stored in DB.
- **Git & Container Hygiene:** `.env`, `*.db`, `*.sqlite*`, `.venv/`, `__pycache__/`, and generated temporary PDFs are excluded via `.gitignore`.

## 3. Multi-Tenant Isolation & RBAC
- Inbound Meta routing trusts **only** `entry[].changes[].value.metadata.phone_number_id`.
- Database enforces composite FKs `(tenant_id, parent_id)` across tenant-owned relationships.
- `tenant_admin` and `tenant_read` keys accessing another tenant's ID or global tenant create/list/delete endpoints receive `403 Forbidden`.
- `tenant_read` keys cannot perform write/mutation/deletion operations (`403 Forbidden`).
- Staff WhatsApp `/resume <id>` scopes lookup strictly to the webhook's tenant and silently ignores unauthorized senders without disclosing customer existence.

## 4. AI Safety, Prompt-Injection Defense & Privacy
- **Zero-Training Paid API Requirement:** Production traffic must use paid zero-training API tiers (e.g., Gemini Paid Tier or Vertex AI) — never free/unpaid tiers that permit model training or human review.
- **Meta Business-Scope Policy (Jan 2026):** System prompt restricts Ziva AI strictly to business support and commerce for the resolved tenant; deflects general-purpose chat (coding help, trivia, poems). First AI turn discloses automated assistant status and human escalation option.
- **Prompt-Injection Isolation:** PDF uploads validated for ≤10 MB, page cap, and `%PDF-` magic bytes; encrypted/corrupt/scanned-image PDFs rejected with `422`. Extracted chunks and customer text are wrapped in explicit untrusted-data XML tags.
- **Deterministic Post-LLM Verification:** Model-reported `grounded=True` is never trusted alone; quoted prices, MOQs, SKUs, and GST rates are cross-checked against structured DB values before sending. Any mismatch trips Pause Lock and suppresses the unverified reply.
- **Cost & Abuse Guardrails:** Worker-side per-contact burst (`5 msgs/min`) and daily AI cap (`25 replies/day`); native Gemini `thinkingBudget=0` and `max_output_tokens <= 400`; monthly tenant alert at `80%` and Desk fallback at `100%`.

## 5. Logging, Errors & Operational Hardening
- Structured JSON logs include `request_id` / correlation ID and redact tokens, API keys, secrets, `Authorization` headers, `X-Hub-Signature-256`, emails, and full customer phone numbers/PII.
- Production error handlers never leak tracebacks, SQL queries, or secret values.
- `/docs`, `/redoc`, and `/openapi.json` are gated by `ENABLE_OPENAPI_DOCS` (`true` in local/dev, `false` default in `prod`).
- **Meta Webhooks mTLS:** If mTLS is enabled behind a reverse proxy, pin/trust `meta-outbound-api-ca-2025-12.pem` (post-March 2026 CA cutover).
- **403 Alerting:** Meta retries non-`200` webhook responses (including `403`) for up to 7 days; alert on `403` spikes during secret rotation.
