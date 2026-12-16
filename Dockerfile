# ── Runtime image ────────────────────────────────────────────────────────────
# Python 3.12 — the codebase uses PEP 604 unions (X | None) in annotations and
# aiogram 3.x requires >=3.10, so 3.9 is NOT supported.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Only curl is needed for the container healthcheck — no compilers in runtime.
RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

COPY backend/requirements.lock .
# Deploy from the lock so rebuilds are reproducible: requirements.txt lists
# ranges, and a fresh build could otherwise pick up a new (untested) release.
RUN pip install --no-cache-dir -r requirements.lock

COPY backend/ .

# Run as an unprivileged user
RUN adduser --disabled-password --gecos "" --uid 10001 appuser \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD curl -fsS http://localhost:8000/health || exit 1

# `--forwarded-allow-ips` decides whose X-Forwarded-For uvicorn believes when it
# rewrites `request.client.host`. `*` means "anyone", so a client talking to the
# container directly could claim `127.0.0.1` and then be treated as a trusted
# proxy by the rate limiter — a fresh bucket per request. Only loopback is
# trusted by default; add your proxy's address here (and to TRUSTED_PROXIES)
# when it is not on this host.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips=127.0.0.1"]
