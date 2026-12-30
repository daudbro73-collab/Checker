<div align="center">
  <h1>🛡️ AML Guard</h1>
  <p><strong>Production-ready Anti-Money Laundering API for crypto compliance</strong><br/>
  Analyzes wallets across 5 blockchains · Scores risk 0–100 · Generates PDF reports · Runs inside Telegram</p>

  [![Python](https://img.shields.io/badge/Python-3.10%E2%80%933.12-3776AB?style=flat-square&logo=python&logoColor=white)](https://python.org)
  [![FastAPI](https://img.shields.io/badge/FastAPI-0.115-009688?style=flat-square&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com)
  [![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-336791?style=flat-square&logo=postgresql&logoColor=white)](https://postgresql.org)
  [![Redis](https://img.shields.io/badge/Redis-7-DC382D?style=flat-square&logo=redis&logoColor=white)](https://redis.io)
  [![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?style=flat-square&logo=docker&logoColor=white)](https://docker.com)
  [![Telegram](https://img.shields.io/badge/Telegram-Mini_App-2CA5E0?style=flat-square&logo=telegram&logoColor=white)](https://core.telegram.org/bots/webapps)
  [![License: MIT](https://img.shields.io/badge/License-MIT-22c55e?style=flat-square)](LICENSE)
</div>

---

## What Is This?

AML Guard is a **full-stack compliance service** built for crypto exchanges, payment processors, and compliance teams who need to screen blockchain addresses before accepting deposits.

You submit a wallet address → the system fetches on-chain data across **5 networks** in parallel → runs it through a **custom risk scoring engine** (OFAC sanctions, counterparty exposure, behavioral heuristics) → returns a score from 0 to 100 with a detailed breakdown → optionally generates a signed **PDF report** for auditors.

The whole thing is exposed as a **REST API** and embedded as a **Telegram Mini App** with a credit-based billing system.

```
  Wallet Address
       │
       ▼
┌──────────────────────────────────────────────────┐
│  Chain Fetcher (async, parallel)                  │
│  ETH · TRON · BNB · Solana · TON                 │
└─────────────────────┬────────────────────────────┘
                      │
                      ▼
┌──────────────────────────────────────────────────┐
│  Risk Engine                                      │
│  ├─ OFAC sanctions scan      → score 0 or 100    │
│  ├─ Counterparty exposure    → weighted by volume │
│  ├─ Behavioral heuristics    → mixer / tumbler    │
│  ├─ Fake asset detection     → counterfeit USDT   │
│  └─ Label database 10k+      → CEX / DEX / dark  │
└─────────────────────┬────────────────────────────┘
                      │
                      ▼
        Risk Score  0 ──────────────────── 100
                   LOW   CAUTION  HIGH  CRITICAL
                      │
             ┌────────┴────────┐
             ▼                 ▼
         JSON API          PDF Report
      + Telegram         (ReportLab 4,
       Mini App           signed hash)
```

---

## Risk Levels

| Score | Label | Action |
|------:|-------|--------|
| **0 – 19** | ✅ LOW | Safe to proceed — Tier-1 CEX eligible |
| **20 – 39** | ⚠️ CAUTION | Enhanced Due Diligence recommended |
| **40 – 74** | 🚫 HIGH | Compliance review required before processing |
| **75 – 100** | ❌ CRITICAL | Hard block — OFAC hit or confirmed mixer |

---

## Supported Blockchains

| Chain | Native | USDT | Tokens | Tx Graph | Deep Graph |
|-------|:------:|:----:|:------:|:--------:|:----------:|
| Ethereum | ✅ | ✅ | ✅ | ✅ | ✅ |
| TRON | ✅ | ✅ | ✅ | ✅ | ✅ |
| BNB Smart Chain | ✅ | ✅ | ✅ | ✅ | ✅ |
| Solana | ✅ | ✅ | ✅ | ✅ | ✅ |
| TON | ✅ | ✅ | ✅ | ✅ | — |

---

## Key Features

- **Multi-hop graph expansion** — traces funds up to N hops deep, identifies indirect exposure to sanctioned entities
- **Rotating USDT deposit pool** — users are assigned pool addresses in rotation, auto-screened against OFAC before crediting
- **Deposit claim codes** — each user has a personal code (e.g. `AML7K2QX9`) that must be written in the transfer memo/comment. This is what makes a deposit attributable: without it, any user holding a public tx hash could claim someone else's transfer. Transfers sent without the code are refused automatically and must be credited manually by an admin (the audit trail records who did it)
- **Telegram Stars payments** — one-click credit purchases inside Telegram with idempotency guarantees
- **Background monitoring workers** — async Celery-style workers track flagged wallets continuously
- **Alembic migrations** — full schema versioning, zero-downtime upgrades
- **Rate limiting** — SlowAPI per real client IP (trusted-proxy aware: Cloudflare / Nginx via `TRUSTED_PROXIES`); auth, payments, checks and public verify endpoints are all limited
- **Tamper-evident PDF reports** — every report embeds a unique, non-guessable `report_id` and a SHA-256 content hash, verifiable at `/api/v1/verify/{id}` (hash integrity, not a PKI signature)
- **pytest test suite** — 17 modules / 114 tests covering payments, auth, graph, billing and regression guards for fixed production bugs

---

## Tech Stack

| Layer | Choice | Why |
|-------|--------|-----|
| API | FastAPI + uvicorn | Async, auto-OpenAPI, fastest Python framework |
| ORM | SQLAlchemy 2.0 | Async sessions, type-safe queries |
| DB | PostgreSQL 16 | JSONB for flexible tx data, full ACID |
| Cache | Redis 7 | Rate limiting, daily counters, dedup |
| Auth | JWT + HMAC (Telegram initData) | Dual auth: web + Telegram |
| PDF | ReportLab 4 | Full control over layout, fonts, charts |
| Graph UI | Cytoscape.js | Interactive transaction graph in browser |
| Payments | Telegram Stars + USDT (multi-chain, memo claim code) | No card required for users |
| Deploy | Docker Compose + Cloudflare Tunnel | Zero-port-exposure production setup |
| Migrations | Alembic | Versioned, reversible schema changes |
| Tests | pytest + pytest-asyncio | Async-native test runner |

---

## API Reference

| Method | Endpoint | Auth | Description |
|--------|----------|:----:|-------------|
| `POST` | `/auth/register` | — | Create account |
| `POST` | `/auth/token` | — | JWT login |
| `POST` | `/auth/telegram` | — | Telegram OAuth via initData HMAC |
| `GET` | `/auth/me` | 🔒 | Current user & credit balance |
| `POST` | `/check` | 🔒 | Run AML check (costs 1 credit) |
| `GET` | `/history` | 🔒 | Paginated check history |
| `POST` | `/payments/create` | 🔒 | Create Stars/USDT payment session |
| `POST` | `/payments/stars/webhook` | HMAC | Telegram Stars fulfillment callback |
| `GET` | `/api/v1/verify/{id}` | — | Public report verification |
| `GET` | `/graph/deep` | 🔒 | Multi-hop graph (depth, filters) |
| `POST` | `/monitors/` | 🔒 | Subscribe to wallet monitoring |
| `GET` | `/api/v1/docs` | — | API reference page (endpoint list public, shapes need a key) |
| `GET` | `/api/v1/openapi.json` | 🔑 | OpenAPI 3.1 schema |

Interactive docs are **off in production** (`docs_url=None`, `openapi_url=None`): the
endpoint map is not public. Paying API customers get the same schema at
`/api/v1/openapi.json` by sending `X-API-Key`, and a dependency-free reference page at
`/api/v1/docs` — no Swagger bundle from a CDN, and the key never travels in a URL.
Locally (`ENVIRONMENT=development`) the stock `/docs` is still available.

---

## Quick Start

```bash
# 1. Clone
git clone https://github.com/daudbro73-collab/Checker.git
cd Checker

# 2. Configure
cp .env.example backend/.env
# Required: SECRET_KEY (32+ chars), BOT_TOKEN, WEBAPP_URL
# Payments: PAYMENT_ADDRESS_*, TREASURY_ADDRESS_*, WEBHOOK_SECRET
# Optional: TRONGRID_API_KEY, SOLANA_RPC_URL, SENTRY_DSN, TRUSTED_PROXIES

# 3. Install
cd backend && python -m venv .venv && source .venv/bin/activate
pip install -r requirements.lock   # exact pinned versions (CI tests this set)
# requirements.txt lists ranges and is what you edit to add/upgrade a dependency

# 4. Init DB (Alembic owns the schema in every environment — never create_all)
alembic upgrade head
python scripts/seed_admin.py   # requires ADMIN_PASSWORD in production
```


### Docker (Production)

```bash
cp .env.example .env   # fill all secrets (WEBHOOK_SECRET is required in prod)
docker compose up -d   # api + postgres + redis + worker + bot
```

The image is built on **Python 3.12**, installs `requirements.lock`, and runs as
a non-root user. Migrations run automatically before the API starts.

Every container has a real liveness check, not a `sys.exit(0)` stub:

| Service | Check |
|---|---|
| `aml-backend` | `curl -f http://localhost:8000/health` |
| `aml-worker` | `healthcheck_worker.py` — fails if the heartbeat is >5 min old |
| `aml-bot` | `healthcheck_bot.py` — same, for Telegram polling |

### Backups

PostgreSQL is the only authoritative store — balances, payments, checks and
API keys. Redis holds caches, heartbeats and the daily quota counters, all of
which rebuild themselves, so restoring the database is a complete restore.

```bash
cd backend
python scripts/backup_db.py --out /backups --keep 7
```

The script refuses to report success unless the backup can be read back:
PostgreSQL dumps are `pg_dump --format=custom` validated with
`pg_restore --list` (a dump that dies halfway still leaves a file of plausible
size); SQLite uses `sqlite3.Connection.backup()`, which is safe while the app
is writing, then `PRAGMA integrity_check`. It exits non-zero on failure, so a
cron entry can alert.

```cron
# nightly at 03:15, keep two weeks
15 3 * * * cd /srv/checker/backend && /srv/checker/backend/.venv/bin/python \
           scripts/backup_db.py --out /backups --keep 14 >> /var/log/checker-backup.log 2>&1
```

Verify any backup at any time, without restoring it:

```bash
python scripts/backup_db.py --verify /backups/checker-20261215-031500.dump
```

Restore:

```bash
# PostgreSQL — into an empty database
createdb -h localhost -U aml aml_restored
pg_restore --dbname postgresql://aml:PASSWORD@localhost/aml_restored \
           --no-owner --no-privileges /backups/checker-20261215-031500.dump
# then point DATABASE_URL at aml_restored and run: alembic upgrade head

# SQLite — stop the app first, then replace the file
cp /backups/checker-20261215-031500.sqlite ./aml.db
```

`tests/test_backup.py` restores a real dump into a scratch database and
compares row counts, the summed balance and the Alembic revision, so a change
that breaks restore fails CI rather than the recovery.

---

## Project Structure

```
Checker/
├── backend/
│   ├── main.py               # FastAPI entry, lifespan, CORS
│   ├── config.py             # Pydantic Settings (env-driven)
│   ├── database.py           # SQLAlchemy models + init_db
│   ├── dependencies.py       # JWT guard, get_current_user
│   ├── routers/
│   │   ├── auth.py           # Register, login, Telegram OAuth
│   │   ├── payments.py       # Stars webhook, USDT, deposit pool
│   │   ├── account.py        # Profile, history, credit balance
│   │   └── monitors.py       # Wallet monitoring CRUD
│   ├── services/
│   │   ├── risk_engine.py    # ⭐ Core scoring (800+ lines)
│   │   ├── chain.py          # Async multi-chain fetcher
│   │   ├── sanctions.py      # OFAC + custom blocklist
│   │   ├── graph.py          # 1-hop transaction graph
│   │   ├── deep_graph.py     # N-hop recursive expansion
│   │   ├── report_v2.py      # PDF generator + report id/hash
│   │   ├── billing.py        # Credit deduction + refunds
│   │   ├── deposit_pool.py   # Rotating address pool
│   │   └── payments/         # Stars + provider adapters
│   ├── alembic/              # DB migrations (versioned)
│   ├── tests/                # pytest modules
│   ├── static/               # JS bundles (no inline script in templates)
│   │   ├── index.js          # Landing page logic
│   │   └── webapp.js         # Mini App logic
│   └── templates/
│       ├── webapp.html       # Telegram Mini App (Cytoscape)
│       └── index.html        # Public landing page
├── Dockerfile
├── docker-compose.yml
└── .env.example
```

---

## Security

- JWT tokens (PyJWT) with configurable expiry + refresh
- Telegram `initData` validated via HMAC-SHA256 (bot token as key)
- Bcrypt password hashing (passlib, rounds=12)
- Rate limiting per real IP (SlowAPI + Cloudflare CF-Connecting-IP header), with counters
  in Redis so a limit means the same thing on every worker; if Redis is unreachable the
  limiter falls back to per-process counters instead of failing requests
- CORS restricted to explicit origin list
- Security headers on every response (nosniff, frame options, referrer policy, HSTS in production)
- Strict CSP without `'unsafe-inline'` in `script-src`: all page JavaScript is served from
  `/static/*.js` and every interaction goes through delegated `data-action` listeners, so
  an injected inline script or `onclick` is blocked by the browser rather than merely escaped
- OpenAPI docs disabled in production; paying customers reach the same schema through
  `/api/v1/openapi.json` with their `X-API-Key` (never through a URL) and a
  dependency-free reference page at `/api/v1/docs`.
- Dependency audit (`pip-audit --strict`) blocks the build on any advisory in the pinned
  lock, with one documented exception: CVE-2026-137940 in Pillow, an `ImageMath`
  overflow over untrusted TIFF pixels. This service decodes no images — Pillow is a hard
  import of reportlab and the PDF draws text and vector shapes only — and no fixed
  release exists yet. `tests/test_dependency_surface.py` fails the day the application
  imports PIL, which is when that exception stops being safe.
- Rate limiting on all auth/payment/check/verify endpoints
- `X-Forwarded-For` honoured only from `TRUSTED_PROXIES` (no IP spoofing of free checks)
- Referral bonuses paid on first **paid** top-up only, with a rolling weekly cap
- All secrets via environment variables — nothing hardcoded
- Dependencies pinned in `requirements.lock` and audited on every push (`pip-audit
  --strict`, blocking); Dependabot opens weekly PRs so bumps are tested, not improvised
  after an advisory lands
- OFAC screen runs **before** crediting any crypto deposit

---

## Tests

```bash
cd backend && pytest tests/ -v --tb=short
```

CI runs the same suite on every push via `.github/workflows/ci.yml`:
`pyflakes` fatal-error gate → import app → *import must not create schema* →
`alembic upgrade head` (console script, as in Docker) → pytest. It installs from
`requirements.lock` and fails if `requirements.txt` resolves to different
versions, so the deploy path is the one that gets tested. A separate job runs
`pip-audit -r requirements.lock --strict`, so a known CVE in the pinned set fails
the build instead of shipping. Coverage is gated for the thirty-six modules a verdict, a
deposit, a sweep decision or a backup is built from — `chain`, `analysis`, `risk_engine`, `deposit_pool`,
`deposit_screening`, `graph`, `graph_expander`, `live_signals`, `billing`,
`payments.stars`, `bot`, `redis_client`, `main`, the `worker` and its
`monitor_worker`/`treasury_worker` jobs, `sync_worker`, `sanctions`, `deposit_keys`, `token_security`, `http_client`, `ton_service`, `report_v2`, `solana_service`, `deep_graph`, `known_entities`,
`prices`, `volumes`, `email_notify`, `api_docs`, `scripts.backup_db`, and the
`auth`/`payments`/`monitors`/`account`/`admin`
routers — `--cov-fail-under=80` (currently 89–100% each, 95.41% combined) — so they
cannot silently drift back to untested. A third
group of tests reads the deployment files themselves: every `COPY` in the
Dockerfile resolves, ports agree between image, compose and healthcheck, compose
commands and healthcheck scripts exist, `/health` really says 503 when the
database is gone, and the image never trusts `X-Forwarded-For` from arbitrary
peers (no docker daemon needed for any of it).

Covers: Stars fulfillment idempotency · Stars↔USD conversion · USDT payment sessions · JWT auth flow · HMAC Telegram validation · graph expansion depth · deposit pool rotation · billing deductions · deposit claim attribution · shared HTTP client reuse · fake-asset detection (BUSD/USDT clones, hostile `decimals`) · report honesty (no invented figures, shields read real keys) · Solana deposit verification (mint + token-account owner) · strict CSP (no inline handlers/scripts may return)

---

<div align="center">
  <strong>Built by Rustam Berheev</strong><br/>
  <a href="https://github.com/daudbro73-collab">github.com/daudbro73-collab</a>
</div>
