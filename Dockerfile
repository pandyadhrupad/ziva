FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080

WORKDIR /app

# Create non-root runtime user
RUN groupadd --system ziva && useradd --system --gid ziva --create-home ziva

COPY pyproject.toml requirements.txt ./
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY app ./app
COPY scripts ./scripts
COPY alembic.ini ./

RUN chown -R ziva:ziva /app

EXPOSE 8080

# Ensure the mounted /data volume is writable by ziva, run Alembic on this single machine, then exec uvicorn as PID 1.
CMD ["sh", "-c", "mkdir -p /data && chown ziva:ziva /data && if [ -f /data/ziva.db ]; then chown ziva:ziva /data/ziva.db*; fi && exec setpriv --reuid=ziva --regid=ziva --init-groups env HOME=/home/ziva sh -c 'alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port 8080 --proxy-headers --forwarded-allow-ips=\"*\"'"]
