FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000

WORKDIR /app

# Create non-root runtime user
RUN groupadd --system ziva && useradd --system --gid ziva --create-home ziva

COPY pyproject.toml requirements.txt ./
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY app ./app
COPY scripts ./scripts
COPY alembic.ini ./

RUN chown -R ziva:ziva /app
USER ziva

EXPOSE 8000

# Run migrations via a dedicated release job (`alembic upgrade head`) — never concurrently on boot.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*'"]
