# Ziva API (`ziva-api`) — Build Status

Updated at the end of every phase with actual executed command output.

## Pre-Phase 0 — Documentation & Plan Gate
- **Status:** Complete
- **Workspace:** `C:\Users\dhrup\Desktop\projects\ziva`
- **Python:** `3.13.14` (`.venv\`)
- **Note on Git:** No local `.git` inside `ziva\`; parent `C:\Users\dhrup` has an uncommitted `.git` (not touched).
- **Note on Product Parity Input:** `docs/PRODUCT_PARITY_INPUT.md` absent in workspace. Following Honest Parity Rule, no live `ziva.dhrupad.dev` copy or stale pre-2025 Meta INR rates were fabricated; `ziva-demo` seed text is explicitly flagged as placeholder pending human confirmation.

## Phase 1 — Durable Spine, Schema, Inbound Parser & Meta Client
- **Status:** Complete (`21 passed`, `ruff=0`, `ruff_fmt=0`, `mypy=0`, `bandit=0`)

## Phase 2 — Multi-Tenant Routing, Ziva Desk, Consent, API Keys & Admin CRUD
- **Status:** Complete (`27 passed`, `ruff=0`, `ruff_fmt=0`, `mypy=0`, `bandit=0`)

## Phase 3 — Ziva AI (Deterministic Grounding, Cost Caps, Pause Lock & 3-Bullet Brief)
- **Status:** Complete (`34 passed`, `ruff=0`, `ruff_fmt=0`, `mypy=0`, `bandit=0`)

## Phase 4 — Ziva Flow, GST Invoices, Compliance, Recovery & Deployment
- **Status:** Complete (all code/test/lint/type/security gates green; 1 unpatched upstream transitive CVE tracked)
- **Key Files Created/Updated:**
  - `app/adapters/commerce_verifiers.py` (Razorpay hex HMAC + required ID `400`; Shopify b64 HMAC + required ID `400`; Stripe multi-`v1` secret rotation + 5m replay window; Custom `X-Ziva-Signature`)
  - `app/api/flow_webhooks.py` (`POST /webhooks/flow/{source}/{tenant_slug}` durable commit before `200 OK`)
  - `app/services/invoice_service.py` (pure-Python `fpdf2` + `uharfbuzz` + bundled real Noto TTFs, exact `Decimal` CGST+SGST vs IGST math, Rule 46-oriented fields, immutable snapshots, sequential ≤16-char FY invoice number tied to `flow_event_id`)
  - `app/services/flow_service.py` (Utility template dispatch for externally supplied payment links, order/dispatch updates, and GST invoice PDF upload + delivery)
  - `app/services/deletion_service.py` (`DELETE /admin/tenants/{tenant_id}/contacts/{wa_id_or_bsuid}` hard-delete + cascade, invoice detach/scrub, `flow_events`/`webhook_events`/`outbox_events` PII scrubbing with non-PII tombstones, `notification_attempts` redaction, non-PII deletion receipt)
  - Updated `app/api/admin.py` (`POST /messages/template`, `GET /flow-events`, `GET /invoices`, `DELETE /contacts/{wa_id_or_bsuid}`), `app/worker/runner.py`, `app/main.py`
  - `Dockerfile`, `.dockerignore`, `render.yaml`, `.github/workflows/ci.yml`, `requirements.txt`, `README.md`
  - `tests/test_phase4_flow_gst_deletion.py`
- **Bundled Font Cmap Verification (`fontTools`):**
  - `NotoSans-Regular.ttf` (556,328 bytes): `0x20b9` (`₹`) = `True`, `0x41` (`A`) = `True`
  - `NotoSans-Bold.ttf` (558,012 bytes): `0x20b9` (`₹`) = `True`, `0x54` (`T`) = `True`
  - `NotoSansGujarati-Regular.ttf` (173,540 bytes): `0xa85` (`અ`), `0xaaa` (`પ`), `0xa9f` (`ટ`) = `True`
  - `NotoSansDevanagari-Regular.ttf` (215,028 bytes): `0x930` (`र`), `0x936` (`श`), `0x935` (`व`) = `True`
- **Real Final Gate Results:**
  - `pytest`: `38 passed in 14.81s` (0 failed, 0 skipped, 0 warnings)
  - `ruff check app scripts tests`: `All checks passed!`
  - `ruff format --check app scripts tests`: `55 files already formatted`
  - `mypy app scripts tests`: `Success: no issues found in 53 source files`
  - `bandit -r app scripts -c pyproject.toml -q`: exit `0` (0 issues)
  - `pip-audit -r requirements.txt`: exit `1` — upgraded `cryptography` (`46.0.7` -> `51.0.1`) and `pypdf` (`6.21.4` -> `7.4.2`) to resolve 8 of 9 CVEs; 1 upstream transitive vulnerability remains with no fix version yet (`pillow 13.0.0`, `CVE-2026-137940`).
- **Unexecuted / Deferred Items:**
  - Live PostgreSQL 16 integration & migration round-trip (`TEST_DATABASE_URL` not set locally; configured in `.github/workflows/ci.yml`).
  - Live Meta Graph API, Gemini Paid Tier, Google Sheets, Resend/SMTP, and Razorpay/Shopify/Stripe calls (all tested with deterministic mocks locally).

## Update v2 — Worker Observability, Local Token Reset & Replay Harness
- **Branch:** `fix/worker-observability-replay`
- **Circuit-Breaker Audit:**
  - `token_health_status = "degraded"` latched in `app/services/outbound_policy.py` (`apply_meta_send_result` on `auth_error` / HTTP `401` / Meta `190`) and `app/services/status_handler.py` (`_handle_tenant_error_actions` on status `190`).
  - `outbound_paused_reason = "meta_131031"` latched in `app/services/outbound_policy.py` and `app/services/status_handler.py` on Meta `131031`.
  - Existing Admin path: `GET /admin/tenants/{id}` and `PATCH /admin/tenants/{id}` (API key required; all envs). No local/dev-only CLI reset helper previously existed.
- **Changes Added:**
  - Concise structured `INFO` logging (with `correlation_id`, `tenant_id`, and `wa_message_id`, never tokens/secrets/phones) in `app/worker/runner.py`, `app/worker/__main__.py`, `app/services/outbound_policy.py`, and `app/adapters/meta_client.py`.
  - Local/dev-only CLI `scripts/reset_tenant_health.py` (refused in `staging`, `prod`, and Cloud Run `K_SERVICE`; writes `AuditLog`).
  - Windows PowerShell 5.1 replay & SQLite assertion harness `scripts/smoke_replay.ps1` (reads `META_APP_SECRET` from `.env` without printing it; signs raw UTF-8 bytes; posts via `curl.exe --data-binary`).
  - Tests in `tests/test_worker_observability_and_reset.py`; CLI usage documented in `README.md`.
