# Ziva API (`ziva-api`)

Stateless, multi-tenant WhatsApp Cloud API backend powering **Ziva** by **Kushlav Technologies** (`https://ziva.dhrupad.dev`) — **Ziva Desk**, **Ziva AI**, and **Ziva Flow**.

> **Honest Parity Note:** `docs/PRODUCT_PARITY_INPUT.md` is not present in this repository. Seeded `ziva-demo` copy and pricing references are explicitly marked as configurable placeholders pending human confirmation.

## Local Development (Windows 11 / Windows PowerShell 5.1)

```powershell
# 1. Create and activate virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -e ".[dev]"

# 2. Configure environment (generate Fernet key + fill secrets)
Copy-Item .env.example .env
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

# 3. Run migrations & idempotent demo seed
alembic upgrade head
python -m scripts.seed

# 4. Run API server (Terminal 1)
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000

# 5. Run durable inbox/outbox worker (Terminal 2)
python -m app.worker --loop
# Or drain once:
python -m app.worker --once
```

### Local Tunnel & Webhook Smoke Test (PowerShell 5.1)

```powershell
# Expose local API over HTTPS for Meta test webhooks
cloudflared tunnel --url http://127.0.0.1:8000

# Never pass inline double-quoted JSON to curl.exe in PS 5.1 — use --data-binary "@file.json":
curl.exe -X POST "http://127.0.0.1:8000/webhook" `
  -H "Content-Type: application/json" `
  -H "X-Hub-Signature-256: sha256=<computed_hex>" `
  --data-binary "@payload.json"

# One-command signed replay + SQLite summary (reads META_APP_SECRET from .env without printing it)
.\scripts\smoke_replay.ps1 -TargetUrl "https://ziva-dev.kushlav.tech/webhook"
# Dry run without sending:
.\scripts\smoke_replay.ps1 -DryRun

# Local/dev-only reset after Meta 190 / 131031 (refused in staging, prod, and Cloud Run)
python -m scripts.reset_tenant_health --slug ziva-demo --dry-run
python -m scripts.reset_tenant_health --slug ziva-demo
```

### Verification Commands (PowerShell 5.1)

```powershell
ruff check app scripts tests
ruff format --check app scripts tests
mypy app scripts tests
bandit -r app scripts -c pyproject.toml
pip-audit
pytest
```

## Meta Sandbox (`+1 555`) -> Live (`+91`) Zero-Code-Change Cutover
1. Verify `GET /webhook` with `hub.verify_token == $env:META_VERIFY_TOKEN` and point Meta App callback URL to `https://ziva-api.dhrupad.dev/webhook`.
2. Swap from test number (`+1 555`) to live `+91` WABA number purely via `PATCH /admin/tenants/{id}` (`phone_number_id`, `waba_id`, encrypted System User `access_token`) — zero code edits or redeploys.
3. Monitor `POST /webhook` HTTP `403` spikes (Meta retries non-`200`, including `403`, for up to 7 days during secret rotations).
4. If enabling Meta Webhooks mTLS on your reverse proxy, trust `meta-outbound-api-ca-2025-12.pem` (post-March 2026 CA cutover).

## Google Cloud Run Deployment (Container / Linux Commands)
Cloud Run deployments **require PostgreSQL** (Cloud SQL, Neon, or Supabase) — never SQLite.

```bash
# Build & push container
gcloud builds submit --tag gcr.io/<PROJECT_ID>/ziva-api:v1

# Run migrations as a dedicated job (never concurrently across replica boots)
gcloud run jobs execute ziva-api-migrate --region asia-south1 --wait

# Primary API service (separate from worker)
gcloud run deploy ziva-api \
  --image gcr.io/<PROJECT_ID>/ziva-api:v1 \
  --region asia-south1 \
  --set-env-vars APP_ENV=prod,ENABLE_OPENAPI_DOCS=false,RUN_INLINE_WORKER=false,ALLOW_DEV_TOKEN_FALLBACK=false,META_GRAPH_API_VERSION=v27.0 \
  --set-secrets DATABASE_URL=ziva-db-url:latest,META_APP_SECRET=meta-app-secret:latest,META_VERIFY_TOKEN=meta-verify-token:latest,TOKEN_ENCRYPTION_KEYS=token-enc-keys:latest,ADMIN_API_KEY=admin-api-key:latest,LLM_API_KEY=llm-api-key:latest

# Durable worker service (or job)
gcloud run deploy ziva-worker \
  --image gcr.io/<PROJECT_ID>/ziva-api:v1 \
  --region asia-south1 \
  --no-cpu-throttling --min-instances 1 \
  --command python --args="-m,app.worker,--loop" \
  --set-env-vars APP_ENV=prod,ALLOW_DEV_TOKEN_FALLBACK=false,META_GRAPH_API_VERSION=v27.0 \
  --set-secrets DATABASE_URL=ziva-db-url:latest,TOKEN_ENCRYPTION_KEYS=token-enc-keys:latest,LLM_API_KEY=llm-api-key:latest
```

- **Single-service option:** Set `RUN_INLINE_WORKER=true` with `--no-cpu-throttling` and PostgreSQL (still backed by durable DB inbox/outbox tables).
- **DNS (`Name.com`):** Add `CNAME` `ziva-api` -> Cloud Run domain-mapping target (`ghs.googlehosted.com.`).
- **Invoice archival:** Store long-term GST PDF archives in Google Cloud Storage if required beyond DB `pdf_sha256` + WhatsApp media delivery.
- **Backup & restore drill:** Periodically dump PostgreSQL (`pg_dump`) into encrypted storage and restore into a scratch DB, then run `alembic current` and verify row counts before live cutover.

## Documentation Pack
See [`docs/`](docs/): `ARCHITECTURE.md`, `DATABASE_SCHEMA.md`, `SECURITY.md`, `API_CONTRACTS.md`, `IMPLEMENTATION_PLAN.md`, `DECISIONS.md`, `PRODUCTION_READINESS.md`, and `BUILD_STATUS.md`.
