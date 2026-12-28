# Ziva API (`ziva-api`) — API Contracts

## 1. Error Response Format
All `4xx`/`5xx` JSON errors (except `GET /webhook` challenge plain-text response) return:
```json
{
  "error": {
    "code": "string_machine_code",
    "message": "Safe human-readable description",
    "request_id": "uuid-or-correlation-id"
  }
}
```
Never include stack traces, raw SQL, secrets, or unredacted PII in error payloads.

## 2. Health & Readiness
- `GET /health` -> `200 OK` `{ "status": "ok" }` (fast liveness, no DB call).
- `GET /ready` -> `200 OK` `{ "status": "ready", "database": "ok" }` or `503 Service Unavailable` if DB ping fails.

## 3. Meta WhatsApp Webhooks
- `GET /webhook?hub.mode=subscribe&hub.verify_token=...&hub.challenge=...`
  - Constant-time compare `hub.verify_token` against `META_VERIFY_TOKEN`.
  - Success: `200 OK` `text/plain` exact `hub.challenge`. Failure: `403 Forbidden`.
- `POST /webhook`
  - Header: `X-Hub-Signature-256: sha256=<hex>` (verified over exact raw request bytes).
  - Body max size enforced before parsing (`413 Payload Too Large` on oversize).
  - Bad/missing signature: `403 Forbidden` (subject to unauthenticated/bad-sig flood HTTP `429`).
  - Valid signature: verify `object == "whatsapp_business_account"`. Gracefully ignore non-`messages` `changes[].field` values (log warning for `account_update` / `message_template_status_update`). Persist into `webhook_events` and commit -> `200 OK` `{ "status": "accepted" }`. DB failure -> `503 Service Unavailable`. Never return `429` for valid signed Meta deliveries.
  - **Inbound parsing contract:**
    - `contacts[].wa_id`, `contacts[].user_id` -> `bsuid`, `contacts[].parent_user_id` -> `parent_user_id`, `contacts[].profile.username` -> `username`, `contacts[].profile.name` -> `profile_name`.
    - `messages[].from`, `messages[].from_user_id` -> `bsuid`, `messages[].from_parent_user_id` -> `parent_user_id`.
    - Message types: `text`, `interactive` (`button_reply`, `list_reply`), `button` (template quick-reply), unsupported media fallback (`audio`, `image`, `document`, `sticker`, `location`, `reaction`, `unsupported`).
    - `statuses[]`: correlate primarily by `statuses[].id` (`wa_message_id`), capture `recipient_user_id`, monotonic transition using `status_timestamp`, recognize errors `131031`, `131042`, `131030`, `131047`, `132018`, HTTP `401` / code `190`.
  - **Staff WhatsApp command:** `/resume <wa_id_or_bsuid>` (command-prefixed only, digits-only normalized match against `staff_notify_whatsapp` or `staff_notify_bsuid`, tenant-scoped, silently ignored for unauthorized senders).

## 4. Commerce / Flow Webhooks
- `POST /webhooks/flow/{source}/{tenant_slug}` (`source` in `razorpay | shopify | stripe | custom`)
  - Missing tenant or disabled `flow` feature: `404` / `403` (avoid leaking secret existence).
  - Provider verification over raw bytes:
    - `razorpay`: `X-Razorpay-Signature` (HMAC-SHA256 hex) + required `X-Razorpay-Event-Id` (`400` if missing).
    - `shopify`: `X-Shopify-Hmac-Sha256` (HMAC-SHA256 base64) + required `X-Shopify-Webhook-Id` (`400` if missing).
    - `stripe`: `Stripe-Signature` (`t=<unix>,v1=<hex>`, verify ALL `v1=` values, 5-minute replay tolerance) + `event.id` (`400` if missing).
    - `custom`: `X-Ziva-Signature` (HMAC-SHA256 hex, optional timestamp tolerance via `X-Ziva-Timestamp`) + `X-Ziva-Event-Id` or body `event_id` (`400` if missing).
  - Invalid signature / stale timestamp: `403 Forbidden`.
  - Dedupe on `(tenant_id, source, external_event_id)` in `flow_events` + `webhook_events.dedupe_key`; commit before `200 OK` `{ "status": "accepted", "duplicate": bool }`.

## 5. Admin REST API (HTTP `429` Rate Limited, RBAC Enforced)
Authentication: `Authorization: Bearer <key>` or `X-API-Key: <key>`. Bootstrap `ADMIN_API_KEY` grants `platform_admin`.

| Method & Route | Allowed Scopes | Purpose |
| --- | --- | --- |
| `POST /admin/tenants` | `platform_admin` | Create tenant (encrypts tokens/secrets at rest). |
| `GET /admin/tenants` | `platform_admin` | List all tenants (secrets never returned). |
| `GET /admin/tenants/{tenant_id}` | `platform_admin`, matching `tenant_admin`/`tenant_read` | Fetch tenant summary (non-secret fields + booleans indicating configured secrets). |
| `PATCH /admin/tenants/{tenant_id}` | `platform_admin`, matching `tenant_admin` | Update tenant settings, feature flags, prompts, menus, or rotate encrypted secrets. |
| `DELETE /admin/tenants/{tenant_id}` | `platform_admin` | Soft-deactivate or delete tenant. |
| `GET /admin/tenants/{tenant_id}/api-keys` | `platform_admin`, matching `tenant_admin` | List tenant API key metadata (`key_prefix`, `scope`, `revoked_at`, `expires_at`). |
| `POST /admin/tenants/{tenant_id}/api-keys` | `platform_admin`, matching `tenant_admin` (non-platform scopes only) | Issue CSPRNG API key; returns plaintext secret **once**. |
| `DELETE /admin/tenants/{tenant_id}/api-keys/{key_id}` | `platform_admin`, matching `tenant_admin` | Revoke API key. |
| `GET /admin/tenants/{tenant_id}/templates` | `platform_admin`, matching `tenant_admin`/`tenant_read` | List message templates. |
| `POST /admin/tenants/{tenant_id}/templates` | `platform_admin`, matching `tenant_admin` | Register/upsert message template metadata. |
| `PATCH /admin/tenants/{tenant_id}/templates/{template_id}` | `platform_admin`, matching `tenant_admin` | Update approval status or param count. |
| `DELETE /admin/tenants/{tenant_id}/templates/{template_id}` | `platform_admin`, matching `tenant_admin` | Remove template metadata. |
| `GET /admin/tenants/{tenant_id}/leads` | `platform_admin`, matching `tenant_admin`/`tenant_read` | List captured leads & Sheets sync status. |
| `POST /admin/tenants/{tenant_id}/knowledge/upload` | `platform_admin`, matching `tenant_admin` | Upload PDF (≤10 MB, `%PDF-`, page cap; `422` for encrypted/corrupt/scanned); atomic chunk replacement. |
| `GET /admin/tenants/{tenant_id}/knowledge` | `platform_admin`, matching `tenant_admin`/`tenant_read` | List tenant knowledge documents (metadata + chunk counts). |
| `DELETE /admin/tenants/{tenant_id}/knowledge/{doc_id}` | `platform_admin`, matching `tenant_admin` | Delete knowledge document & cascaded chunks. |
| `GET /admin/tenants/{tenant_id}/conversations` | `platform_admin`, matching `tenant_admin`/`tenant_read` | List conversations (`?paused=true` filter supported). |
| `GET /admin/tenants/{tenant_id}/conversations/{conv_id}/messages` | `platform_admin`, matching `tenant_admin`/`tenant_read` | List conversation messages. |
| `POST /admin/tenants/{tenant_id}/conversations/{conv_id}/resume` | `platform_admin`, matching `tenant_admin` | Lift Pause Lock, reset `consecutive_fallbacks`, record `audit_logs`. |
| `POST /admin/tenants/{tenant_id}/messages/template` | `platform_admin`, matching `tenant_admin` | Manual approved Utility template send (smoke test / Flow trigger) via centralized outbound policy. |
| `GET /admin/tenants/{tenant_id}/flow-events` | `platform_admin`, matching `tenant_admin`/`tenant_read` | Inspect Flow webhook events. |
| `GET /admin/tenants/{tenant_id}/invoices` | `platform_admin`, matching `tenant_admin`/`tenant_read` | List issued GST invoices metadata. |
| `DELETE /admin/tenants/{tenant_id}/contacts/{wa_id_or_bsuid}` | `platform_admin`, matching `tenant_admin` | Tenant-scoped contact deletion, PII scrubbing (`flow_events`, `webhook_events`, `outbox_events`, `notification_attempts`), invoice detachment, non-PII deletion receipt. |
| `GET /admin/tenants/{tenant_id}/usage` | `platform_admin`, matching `tenant_admin`/`tenant_read` | Monthly usage counters (`tenant_usage`). |

## 6. Meta Outbound Message Contract
- When `contact.wa_id` is present: `"to": "<wa_id>"`.
- When `contact.wa_id` is `None` (BSUID-only): `"recipient_type": "individual"`, `"recipient": "<bsuid>"` (never put BSUID in `"to"`).
- Reply Buttons: max `3` buttons, title ≤ `20` chars.
- List Messages: max `10` total rows across max `10` sections, section/row title ≤ `24` chars, row description ≤ `72` chars, trigger button text ≤ `20` chars.
- Graph API base URL: `https://graph.facebook.com/{META_GRAPH_API_VERSION}/{phone_number_id}/messages` (default `v27.0`, env-configurable).
