# Ziva API (`ziva-api`) — Production Readiness Checklist

All items below remain **unchecked** until verified by a human operator before live customer traffic.

## 1. Meta WhatsApp Cloud API & Onboarding
- [ ] Confirm latest supported Meta Graph API version & changelog (default env: `META_GRAPH_API_VERSION=v27.0`).
- [ ] Complete Meta Business Verification & App Review (and assess whether staying single-Meta-App or becoming a Meta Tech Provider).
- [ ] Cut over from `+1 555` test number to live `+91` WABA number with zero code changes (DB tenant `phone_number_id` + encrypted System User token).
- [ ] Verify INR billing, GSTIN, and RBI e-mandate on WABA (prevents Meta Error `131042`).
- [ ] Verify Business Account PIN / verification / policy standing (prevents Meta Error `131031`).
- [ ] Create and approve Utility templates in Meta Business Manager (e.g., `staff_escalation_brief` with 3 single-line params, payment-link template, order/dispatch template, GST invoice PDF document template).
- [ ] If Meta Webhooks mTLS is enabled on the reverse proxy, configure trust for `meta-outbound-api-ca-2025-12.pem` (post-March 2026 CA cutover).
- [ ] Configure monitoring alert for `POST /webhook` HTTP `403` spikes (Meta retries non-`200` for up to 7 days) and `outcome_unknown` message states.
- [ ] Configure alerts for Meta error codes `131031`, `131042`, `131047`, `132018`, and token revocation HTTP `401` / error `190`.

## 2. LLM, Privacy & Product Parity
- [ ] Supply **paid, zero-training** LLM API credentials (Gemini Paid Tier or Vertex AI); confirm no customer PII touches unpaid tiers allowing model training or human review.
- [ ] Supply `docs/PRODUCT_PARITY_INPUT.md` (or update `scripts/seed.py` / tenant DB config) with verified live copy from `https://ziva.dhrupad.dev` and current Meta INR per-message rates (current seeded values are explicitly flagged placeholders pending confirmation).
- [ ] Note explicitly to business owners that 24h window eligibility does not imply free cost — utility templates are billed even inside an open 24h window under current Meta per-message billing.
- [ ] Complete legal/policy review of Meta's Business Solution Terms (including Section 4.7) and WhatsApp Business Messaging Policy — prompt-level business-scope restrictions do not substitute for legal review.

## 3. Commerce Webhooks & Payments
- [ ] Provision live per-tenant signing secrets for Razorpay, Shopify, Stripe, and/or Custom Flow sources and store encrypted via `MultiFernet`.
- [ ] Test Stripe webhook secret rotation with multiple `v1=` signatures and verify clock skew (`< 5m`).
- [ ] Note: v1 Flow dispatches externally provided payment links; it does not create checkout links.

## 4. Infrastructure, PostgreSQL & Deployment
- [ ] Provision managed PostgreSQL (Cloud SQL / Neon / Supabase) — never use SQLite on Cloud Run.
- [ ] Set `APP_ENV=prod`, `ENABLE_OPENAPI_DOCS=false`, `ALLOW_DEV_TOKEN_FALLBACK=false`.
- [ ] Generate and store strong secrets in Google Secret Manager: `META_APP_SECRET`, `META_VERIFY_TOKEN`, `TOKEN_ENCRYPTION_KEYS`, `ADMIN_API_KEY` (until replaced by DB `platform_admin` key).
- [ ] Deploy separate Google Cloud Run services for API (`uvicorn --proxy-headers`) and worker (`python -m app.worker --loop`), running `alembic upgrade head` as a dedicated release job (never concurrently on replica boot).
- [ ] Point Name.com `CNAME` for `ziva-api.dhrupad.dev` to Cloud Run domain mapping and confirm TLS certificate.
- [ ] Configure Google Cloud Storage (GCS) archival bucket if long-term immutable GST invoice PDF storage is required beyond DB metadata/hash + WhatsApp media delivery.
- [ ] Execute live `TEST_DATABASE_URL` PostgreSQL 16 integration + migration round-trip test in CI.
- [ ] Execute automated PostgreSQL backup & point-in-time restore drill; document backup retention window for deletion receipts.
- [ ] Track and upgrade transitive `pillow` (currently `13.0.0`) once a patched release resolves `CVE-2026-137940` reported by `pip-audit` (`cryptography==51.0.1` and `pypdf==7.4.2` already upgraded to eliminate the other 8 CVEs).
- [ ] Run `pip-audit` in CI against final pinned `requirements.txt` and resolve any disclosed CVEs.
- [ ] Configure Google Sheets service account credentials & document manual deletion SOP for external Sheets rows upon DPDP erasure requests.
- [ ] Configure outbound email provider (`RESEND_API_KEY` or SMTP) and verify SPF/DKIM/DMARC.

## 5. Legal, Tax & Compliance (India)
- [ ] Obtain Chartered Accountant (CA) review of GST invoice PDF template against Rule 46 CGST Rules, HSN/SAC codes, Place of Supply logic, rounding adjustment, reverse charge declaration, credit/debit notes, and e-invoicing turnover thresholds.
- [ ] Review Indian DPDP Act privacy notice, consent logging, retention windows, and statutory GST invoice retention interplay for `/data-deletion` fulfillment.
