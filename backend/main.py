import json
import logging
import os
import secrets
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Optional
from time_utils import iso_utc, utcnow

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from config import get_settings
from database import CheckHistory, ListSnapshot, User
from dependencies import get_api_user, get_current_user, get_optional_user, get_db
from routers import auth
from routers import payments
from routers import account
from routers import monitors
from routers import admin as admin_router
from services.analysis import analyze_wallet, serialize_payload
from services.billing import can_afford_check, charge_for_check, refund_check
from services.address_validation import detect_input_kind
from services.graph_expander import GraphExpanderService
from services.redis_client import count_and_incr_daily, peek_daily, redis_ping
from services.report_v2 import create_premium_pdf, compute_report_metadata
from services.translations import get_trans, SUPPORTED_LANGS
from rate_limit import limiter, get_real_client_ip

settings = get_settings()
ALLOWED_CHAINS = settings.ALLOWED_CHAINS


# Optional Sentry
if settings.SENTRY_DSN:
    try:
        import sentry_sdk
        sentry_sdk.init(dsn=settings.SENTRY_DSN, traces_sample_rate=0.1)
    except Exception:
        pass

# OpenAPI/docs are disabled in production (no public schema/endpoint map).
_docs_kwargs = (
    {"docs_url": None, "redoc_url": None, "openapi_url": None}
    if settings.is_production
    else {}
)
def _bootstrap_deposit_pool() -> None:
    """Sync active deposit addresses from env on boot."""
    try:
        from database import SessionLocal
        from services.deposit_pool import sync_all_pools
        db = SessionLocal()
        try:
            sync_all_pools(db)
        finally:
            db.close()
    except Exception as e:
        logging.getLogger("app").warning("deposit pool bootstrap: %s", e)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Startup/shutdown hooks (replaces the deprecated @app.on_event API)."""
    _bootstrap_deposit_pool()
    yield
    # Release pooled connections cleanly so reloads in dev and container
    # restarts do not leave sockets to the explorers half-open.
    from services.http_client import close_http_client

    await close_http_client()


app = FastAPI(title="AML Guard API", version="1.0.0", lifespan=lifespan, **_docs_kwargs)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.get_cors_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE", "PATCH", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key"],
    max_age=3600,
)


def _request_id() -> str:
    return uuid.uuid4().hex[:16]


@app.middleware("http")
async def _request_context(request: Request, call_next):
    """Attach a request id + access log line to every request.

    Without this, a 500 in production logs a traceback with no way to tie it to
    the request that caused it (or to what the client saw).
    """
    incoming = request.headers.get("X-Request-ID")
    # Only trust a client-supplied id if it is short and url-safe, otherwise a
    # caller could inject junk/newlines into logs.
    req_id = incoming if incoming and len(incoming) <= 64 and incoming.isascii() and incoming.replace("-", "").replace("_", "").isalnum() else _request_id()
    request.state.request_id = req_id
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        elapsed_ms = (time.perf_counter() - started) * 1000
        logger.exception(
            "request failed method=%s path=%s request_id=%s elapsed_ms=%.1f",
            request.method, request.url.path, req_id, elapsed_ms,
        )
        raise
    elapsed_ms = (time.perf_counter() - started) * 1000
    response.headers["X-Request-ID"] = req_id
    logger.info(
        "request method=%s path=%s status=%s elapsed_ms=%.1f request_id=%s",
        request.method, request.url.path, response.status_code, elapsed_ms, req_id,
    )
    return response


def _csp_header_and_policy():
    """Content-Security-Policy for the server-rendered pages.

    The Mini App keeps its JWT in localStorage, so script injection is the
    highest-impact attack here; a CSP is the layer that stops it even when an
    escaping bug slips through. The policy allows exactly the third parties the
    templates use (Tailwind CDN, Google Fonts, flagcdn, crypto icon CDN,
    Telegram).

    script-src has no 'unsafe-inline': as of the inline-code migration, every
    page loads its JavaScript from /static and every interaction goes through a
    delegated listener, so inline scripts and inline handlers are neither used
    nor permitted. style-src keeps 'unsafe-inline' because the templates still
    carry a few style="" attributes and Tailwind injects styles at runtime.

    Enforced in production, report-only elsewhere: enforcing in dev would break
    local work the moment anyone adds an asset host.
    """
    policy = "; ".join(
        [
            # No 'unsafe-inline' here: index/webapp/verify were migrated so that
            # every handler is a delegated listener and every script is served
            # from /static. Keep it that way — an inline script or an onclick
            # added later will be blocked by the browser, which is the point.
            "script-src 'self' https://cdn.tailwindcss.com "
            "https://cdnjs.cloudflare.com https://telegram.org",
            "default-src 'self'",
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
            "font-src 'self' data: https://fonts.gstatic.com",
            "img-src 'self' data: https://flagcdn.com https://raw.githubusercontent.com",
            "connect-src 'self'",
            "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org",
            "base-uri 'self'",
            "form-action 'self'",
            "object-src 'none'",
        ]
    )
    enforce = settings.is_production or settings.CSP_ENFORCE
    header = "Content-Security-Policy" if enforce else "Content-Security-Policy-Report-Only"
    return header, policy


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    """Baseline hardening headers for every response."""
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Permissions-Policy", "geolocation=(), microphone=(), camera=()"
    )
    if settings.is_production:
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
    csp_header, csp_value = _csp_header_and_policy()
    response.headers.setdefault(csp_header, csp_value)
    return response


# Schema ownership: Alembic.
#
# `init_db()` (create_all) used to run on import, which made the schema depend on
# import order and broke `alembic upgrade head` whenever the app had been imported
# first ("table users already exists"). Migrations are now the single source of
# truth in every environment:
#   * production / docker-compose: `alembic upgrade head` before uvicorn
#   * local dev / tests:           `alembic upgrade head` (or rely on tests/fixtures)
# `database.init_db()` remains available for ad-hoc scripts and legacy paths.


app.include_router(auth.router)
app.include_router(account.router)
app.include_router(monitors.router)
app.include_router(payments.router)
app.include_router(admin_router.router)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
static_dir = os.path.join(BASE_DIR, "static")
templates_dir = os.path.join(BASE_DIR, "templates")

app.mount("/static", StaticFiles(directory=static_dir), name="static")
templates = Jinja2Templates(directory=templates_dir)
logger = logging.getLogger("app")

# Explicit logging config: uvicorn only configures its own loggers, so app logs
# (including the request access line above) would otherwise fall back to
# lastResort/WARNING and disappear in production.
if not logging.getLogger().handlers:
    logging.basicConfig(
        level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )


def _internal_error(request: Request, what: str, exc: Exception) -> HTTPException:
    """Log the real cause and give the caller only a correlation id.

    `detail=str(e)` handed internal exception text to the client. Those strings
    routinely contain the full upstream URL, and our RPC providers put the API
    key in the query string (TRONGRID/TRON API keys, TONAPI), so the text is a
    credential leak, not just noise. The request id is already in every log
    line, so support can still find the cause.
    """
    req_id = getattr(request.state, "request_id", "-")
    logging.getLogger("app").error(
        "%s failed request_id=%s: %s", what, req_id, exc, exc_info=True
    )
    return HTTPException(status_code=500, detail=f"{what} failed. Reference: {req_id}")


@app.get("/health")
def health():
    from database import SessionLocal
    from sqlalchemy import text

    status = {"status": "ok", "checks": {}}

    # Одна сессия — гарантированно закрывается через context manager
    try:
        with SessionLocal() as db:
            db.execute(text("SELECT 1"))
            status["checks"]["database"] = "ok"

            latest = db.query(ListSnapshot).order_by(ListSnapshot.synced_at.desc()).first()
            if latest and latest.synced_at:
                age_h = (utcnow() - latest.synced_at).total_seconds() / 3600
                status["checks"]["lists_age_hours"] = round(age_h, 1)
                status["checks"]["lists_stale"] = age_h > 48
                if age_h > 168:
                    status["status"] = "degraded"
            else:
                status["checks"]["lists"] = "never_synced"
    except Exception as e:
        # /health is unauthenticated. The exception text carried the database
        # socket path, database name and driver detail, which is free
        # reconnaissance for anyone who can reach the port.
        status["checks"]["database"] = "error"
        status["status"] = "degraded"
        logging.getLogger("app").warning("health: database check failed: %s", e)

    # A client object answers nothing once the server it pointed at is gone, so
    # the report pings instead of trusting the cached handle.
    status["checks"]["redis"] = "ok" if redis_ping() else "fallback_memory"

    # Pool diagnostics: a number that keeps growing across checks means a
    # client is being created per call instead of reused (or leaked).
    from services.http_client import get_stats

    status["checks"]["http_open_clients"] = get_stats().get("open_clients")

    status["chains"] = sorted(ALLOWED_CHAINS)
    status["price_per_check"] = settings.PRICE_PER_CHECK

    # The container healthcheck is `curl -f /health`, which only fails on a
    # non-2xx status. Returning 200 while the database is down marked the API
    # healthy, and `depends_on: service_healthy` then started the bot and worker
    # against a dead database. Redis has an in-memory fallback, so only the DB
    # can make this endpoint unhealthy.
    if status["checks"].get("database") != "ok":
        raise HTTPException(status_code=503, detail=status)
    return status


@app.get("/")
def read_root(request: Request, lang: str = "en"):
    if lang not in SUPPORTED_LANGS:
        lang = "en"
    return templates.TemplateResponse(request, "index.html", {"trans": get_trans(lang), "lang": lang})


@app.get("/webapp")
def read_webapp(request: Request, lang: str = "en"):
    if lang not in SUPPORTED_LANGS:
        lang = "en"
    return templates.TemplateResponse(request, "webapp.html", {"trans": get_trans(lang), "lang": lang})


@app.get("/privacy")
def privacy_page(request: Request, lang: str = "en"):
    if lang not in SUPPORTED_LANGS:
        lang = "en"
    return templates.TemplateResponse(request, "privacy.html", {"trans": get_trans(lang), "lang": lang})


@app.get("/terms")
def terms_page(request: Request, lang: str = "en"):
    if lang not in SUPPORTED_LANGS:
        lang = "en"
    return templates.TemplateResponse(request, "terms.html", {"trans": get_trans(lang), "lang": lang})


def _save_check(db: Session, user_id, result: dict, is_free: bool = False) -> CheckHistory:
    """
    Persist a check. report_id is unique per report (random nonce), so repeated
    checks of the same wallet on the same day no longer collide.

    Retries once on an (astronomically unlikely) nonce collision.
    """
    created_now = utcnow()
    last_err = None
    for _attempt in range(2):
        share_token = secrets.token_urlsafe(16)
        report_id, sha256_hash, exp_date = compute_report_metadata(
            result.get("chain", "ETH"),
            result.get("address", ""),
            result.get("risk_score", 0),
            created_now,
        )
        result["report_id"] = report_id
        result["sha256"] = sha256_hash
        result["exp_date"] = exp_date

        row = CheckHistory(
            user_id=user_id,
            address=result["address"],
            chain=result["chain"],
            risk_score=result["risk_score"],
            risk_level=result["risk_level"],
            payload_json=serialize_payload(result),
            list_versions_json=json.dumps(result.get("list_versions") or {}),
            is_free=is_free,
            share_token=share_token,
            share_expires_at=created_now + timedelta(days=7),
            report_id=report_id,
            sha256_hash=sha256_hash,
            created_at=created_now,
        )
        db.add(row)
        try:
            db.commit()
            db.refresh(row)
            return row
        except IntegrityError as exc:
            db.rollback()
            last_err = exc
            continue
    raise last_err


def _delete_check(db: Session, row: CheckHistory) -> None:
    """Best-effort cleanup of a saved check that could not be billed."""
    try:
        db.delete(row)
        db.commit()
    except Exception:
        db.rollback()


@app.get("/check-free")
@limiter.limit(settings.RATE_LIMIT_CHECK_FREE)
async def check_wallet_free(
    request: Request,
    address: str = Query(..., max_length=200, description="Wallet address to check"),
    chain: str = Query("ETH", max_length=10),
    current_user: Optional[User] = Depends(get_optional_user),
    db: Session = Depends(get_db),
):
    """Trial check (full demo) — limited per IP/day. Not a stripped express mode."""
    client_ip = get_real_client_ip(request)
    remaining_before = peek_daily(f"free:{client_ip}", settings.FREE_CHECKS_PER_DAY)
    if remaining_before <= 0:
        raise HTTPException(status_code=429, detail="FREE_LIMIT_REACHED")

    result = await analyze_wallet(address, chain, db=db)
    allowed, remaining = count_and_incr_daily(f"free:{client_ip}", settings.FREE_CHECKS_PER_DAY)
    if not allowed:
        raise HTTPException(status_code=429, detail="FREE_LIMIT_REACHED")
    user_id = current_user.id if current_user else None
    row = _save_check(db, user_id, result, is_free=True)
    result["free_checks_remaining"] = remaining
    result["trial"] = True
    result["share_token"] = row.share_token
    result["check_id"] = row.id
    return result


@app.get("/detect")
@limiter.limit("120/minute")
async def detect_address(request: Request, q: str = Query(..., max_length=200)):
    """Auto-detect chain / input kind from pasted text."""
    return detect_input_kind(q)


@app.get("/check")
@limiter.limit(settings.RATE_LIMIT_CHECK)
async def check_wallet(
    request: Request,
    address: str = Query(..., max_length=200, description="Wallet address to check"),
    chain: str = Query("ETH", max_length=10),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not can_afford_check(current_user):
        raise HTTPException(status_code=402, detail="Insufficient balance. Please top up.")

    # 1) Analyze (no charge if it fails)
    result = await analyze_wallet(address, chain, db=db)

    # 2) Persist result first, so a storage failure never costs the user money
    row = _save_check(db, current_user.id, result, is_free=False)

    # 3) Charge only after the result is safely stored; refund on failure
    method = "unknown"
    try:
        method = charge_for_check(db, current_user)
    except Exception:
        _delete_check(db, row)
        raise

    # Refresh: charge_for_check works on a locked row — resync current_user
    db.refresh(current_user)
    result["billing_method"] = method
    result["check_id"] = row.id
    result["share_token"] = row.share_token
    result["balance"] = current_user.balance
    result["check_credits"] = current_user.check_credits or 0
    return result


@app.get("/v1/check")
@limiter.limit(settings.RATE_LIMIT_API_CHECK)
async def api_check(
    request: Request,
    address: str = Query(..., max_length=200, description="Wallet address to check"),
    chain: str = Query("ETH", max_length=10),
    api_ctx=Depends(get_api_user),
    db: Session = Depends(get_db),
):
    """API beta endpoint — X-API-Key header."""
    user, api_key = api_ctx
    result = await analyze_wallet(address, chain, db=db)
    api_key.used_this_month = (api_key.used_this_month or 0) + 1
    db.add(api_key)
    row = _save_check(db, user.id, result, is_free=False)
    db.commit()
    result["check_id"] = row.id
    result["quota_remaining"] = api_key.quota_monthly - api_key.used_this_month
    return result


@app.get("/graph/expand")
@limiter.limit(settings.RATE_LIMIT_CHECK)
async def expand_graph(
    request: Request,
    address: str,
    chain: str = "ETH",
    current_user: User = Depends(get_current_user),
):
    if chain not in ALLOWED_CHAINS:
        raise HTTPException(status_code=400, detail="Unsupported chain")
    try:
        return await GraphExpanderService.expand_graph(chain, address)
    except Exception as e:
        raise _internal_error(request, "Graph expansion", e)


@app.get("/report")
@limiter.limit(settings.RATE_LIMIT_REPORT)
async def get_report(
    request: Request,
    background_tasks: BackgroundTasks,
    address: str,
    chain: str = "ETH",
    lang: str = "en",
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """PDF report — requires auth. Persist + charge only if PDF was generated."""
    if not can_afford_check(current_user):
        raise HTTPException(status_code=402, detail="Insufficient balance for report")

    if lang not in SUPPORTED_LANGS:
        lang = "en"

    result = await analyze_wallet(address, chain, db=db)
    row = _save_check(db, current_user.id, result, is_free=False)

    # Unique temp file — avoids races between concurrent requests
    tmp = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False)
    tmp.close()
    file_path = tmp.name

    method = "unknown"
    try:
        result["lang"] = lang
        method = charge_for_check(db, current_user)
        create_premium_pdf(file_path, result)
    except Exception as exc:
        # Never leave the user charged for a report they did not receive
        if method != "unknown":
            refund_check(db, current_user, method)
        _delete_check(db, row)
        try:
            os.unlink(file_path)
        except OSError:
            pass
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(status_code=500, detail="PDF generation failed. Funds were not charged.")

    safe_address = address.replace("/", "_")[:64]
    background_tasks.add_task(os.unlink, file_path)
    return FileResponse(
        file_path,
        media_type="application/pdf",
        filename=f"AML_Report_{safe_address}.pdf",
    )


@app.get("/share/{token}")
@limiter.limit(settings.RATE_LIMIT_VERIFY)
async def shared_report(token: str, request: Request, format: str = "html", db: Session = Depends(get_db)):
    row = db.query(CheckHistory).filter(CheckHistory.share_token == token).first()
    if not row:
        raise HTTPException(status_code=404, detail="Share link not found")
    if row.share_expires_at and row.share_expires_at < utcnow():
        raise HTTPException(status_code=410, detail="Share link expired")

    payload = json.loads(row.payload_json) if row.payload_json else {
        "address": row.address,
        "chain": row.chain,
        "risk_score": row.risk_score,
        "risk_level": row.risk_level,
    }
    if format == "json":
        return payload
    return templates.TemplateResponse(request, "share.html", {
        "data": payload,
        "token": token,
        "expires_at": iso_utc(row.share_expires_at),
        "check_id": row.id,
    })


@app.get("/data-status")
def data_status(db: Session = Depends(get_db)):
    rows = db.query(ListSnapshot).order_by(ListSnapshot.synced_at.desc()).all()
    seen = {}
    for r in rows:
        if r.source not in seen:
            age_h = (utcnow() - r.synced_at).total_seconds() / 3600 if r.synced_at else None
            seen[r.source] = {
                "version": r.version,
                "synced_at": r.synced_at.isoformat() if r.synced_at else None,
                "record_count": r.record_count,
                "age_hours": round(age_h, 1) if age_h is not None else None,
                "stale": bool(age_h and age_h > 168),
            }
    return {"sources": seen, "banner_stale": any(v.get("stale") for v in seen.values())}


@app.get("/p/{report_id}")
@limiter.limit(settings.RATE_LIMIT_VERIFY)
async def verify_report_page(report_id: str, request: Request, db: Session = Depends(get_db)):
    """Public web verification page for AML Guard reports (/p/AG-...)."""
    clean_id = (report_id or "").strip()
    row = db.query(CheckHistory).filter(
        (CheckHistory.report_id == clean_id) | (CheckHistory.sha256_hash == clean_id)
    ).first()

    if not row:
        return templates.TemplateResponse(request, "verify.html", {
            "found": False,
            "query": clean_id,
        }, status_code=404)

    is_expired = bool(row.share_expires_at and row.share_expires_at < utcnow())

    cex_profile = "Свободный ввод (Tier-1)"
    if row.risk_score >= 75:
        cex_profile = "Блокировка / Hard Reject"
    elif row.risk_score >= 40:
        cex_profile = "Ручной комплаенс / EDD"
    elif row.risk_score >= 20:
        cex_profile = "Повышенное внимание"

    return templates.TemplateResponse(request, "verify.html", {
        "found": True,
        "expired": is_expired,
        "report_id": row.report_id or clean_id,
        "sha256": row.sha256_hash or "n/a",
        "data": {
            "address": row.address,
            "chain": row.chain,
            "risk_score": row.risk_score,
            "risk_level": row.risk_level,
            "cex_verdict": cex_profile,
        },
        "created_at": row.created_at.strftime("%d.%m.%Y %H:%M") if row.created_at else "n/a",
        "expires_at": row.share_expires_at.strftime("%d.%m.%Y %H:%M") if row.share_expires_at else "n/a",
    })


@app.get("/api/v1/verify/{query}")
@limiter.limit(settings.RATE_LIMIT_VERIFY)
async def verify_report_api(request: Request, query: str, db: Session = Depends(get_db)):
    """Public JSON API to verify reports by report_id or SHA-256 for exchanges and merchants."""
    clean_q = (query or "").strip()
    row = db.query(CheckHistory).filter(
        (CheckHistory.report_id == clean_q) | (CheckHistory.sha256_hash == clean_q)
    ).first()

    if not row:
        raise HTTPException(status_code=404, detail={
            "verified": False,
            "status": "NOT_FOUND",
            "message": "Report record not found or forged",
            "query": clean_q,
        })

    is_expired = bool(row.share_expires_at and row.share_expires_at < utcnow())
    return {
        "verified": True,
        "status": "EXPIRED" if is_expired else "VALID",
        "report_id": row.report_id,
        "sha256": row.sha256_hash,
        "address": row.address,
        "chain": row.chain,
        "risk_score": row.risk_score,
        "risk_level": row.risk_level,
        "issued_at": iso_utc(row.created_at),
        "expires_at": iso_utc(row.share_expires_at),
        "verification_url": f"{settings.VERIFY_BASE_URL}/{row.report_id}",
    }


@app.get("/api/v1/docs", include_in_schema=False)
@limiter.limit(settings.RATE_LIMIT_API_CHECK)
def api_docs_page(request: Request):
    """Reference for paying API customers.

    The public app runs with `openapi_url=None`, so a $199/month customer used
    to get a key and no contract. This page renders the same schema without
    publishing it: the endpoint list is readable, the request/response shapes
    are fetched with the key from the browser and never left in a URL.
    """
    from api_docs import render_docs_html

    return HTMLResponse(
        render_docs_html(app.openapi(), title="AML Guard API"),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/v1/openapi.json", include_in_schema=False)
@limiter.limit(settings.RATE_LIMIT_API_CHECK)
async def api_schema(request: Request, api_user=Depends(get_api_user)):
    """OpenAPI 3.1 schema, gated by `X-API-Key`."""
    return JSONResponse(
        app.openapi(),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/graph/deep")
@limiter.limit(settings.RATE_LIMIT_CHECK)
async def get_deep_graph(
    request: Request,
    address: str,
    chain: str = "ETH",
    depth: int = 2,
    current_user: User = Depends(get_current_user),
):
    """Deep multi-hop graph expansion (2-hop / 3-hop) with mixer & taint detection."""
    if chain not in ALLOWED_CHAINS:
        raise HTTPException(status_code=400, detail="Unsupported chain")
    depth_bounded = max(1, min(depth, 3))
    try:
        from services.deep_graph import DeepGraphService
        return await DeepGraphService.expand_deep_graph(chain, address, depth=depth_bounded)
    except Exception as e:
        raise _internal_error(request, "Deep graph expansion", e)



if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8002)
