"""Central configuration — all secrets from environment."""
import os
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse


def _load_dotenv():
    for candidate in (Path(__file__).resolve().parent / ".env", Path(__file__).resolve().parent.parent / ".env"):
        if not candidate.exists():
            continue
        for line in candidate.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


_load_dotenv()


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


class Settings:
    # --- Инициализация ---
    def __init__(self):
        self._validate_secret_key()

    @property
    def is_production(self) -> bool:
        return os.getenv("ENVIRONMENT", "development").lower() == "production"

    def _validate_secret_key(self):
        key = os.getenv("SECRET_KEY", "")
        default_markers = ("CHANGE_ME", "change_me", "local_dev_secret", "REPLACE_WITH",
                           "generate_a_long_random_string_here")
        is_weak = not key or any(m in key for m in default_markers) or len(key) < 32
        if is_weak:
            env = os.getenv("ENVIRONMENT", "development").lower()
            if env == "production":
                raise RuntimeError(
                    "\n\n❌ SECRET_KEY не установлен или слабый!\n"
                    "Сгенерируйте ключ: python3 -c \"import secrets; print(secrets.token_hex(32))\"\n"
                    "Установите в .env: SECRET_KEY=<сгенерированный_ключ>\n"
                )
            # Dev: use deterministic per-project dev key so multi-worker uvicorn
            # and reloads keep sessions valid. Never used in production (guarded above).
            dev_file = Path(__file__).resolve().parent / ".dev_secret_key"
            try:
                if dev_file.exists():
                    os.environ["SECRET_KEY"] = dev_file.read_text().strip()
                else:
                    import secrets as _secrets
                    generated = "dev_" + _secrets.token_hex(32)
                    dev_file.write_text(generated)
                    dev_file.chmod(0o600)
                    os.environ["SECRET_KEY"] = generated
            except Exception:
                os.environ.setdefault("SECRET_KEY", "")
            import warnings
            warnings.warn(
                "⚠️  SECRET_KEY не задан — использую локальный dev-ключ из backend/.dev_secret_key. "
                "Для production задайте SECRET_KEY в .env.",
                stacklevel=3,
            )

    def get_cors_origins(self) -> list:
        """Returns CORS allowed origins, excluding localhost in production."""
        origins = [
            self.WEBAPP_URL,
            "https://web.telegram.org",
            "https://t.me",
        ]
        # Allow configuring extra origins (e.g. marketing site) via env
        extra = (os.getenv("CORS_EXTRA_ORIGINS") or "").strip()
        if extra:
            origins += [o.strip() for o in extra.split(",") if o.strip()]
        if not self.is_production:
            origins += [
                "http://localhost:3000",
                "http://127.0.0.1:3000",
                "http://localhost:8080",
                "http://127.0.0.1:8080",
                "http://localhost:8000",
                "http://127.0.0.1:8000",
            ]
        # Deduplicate while preserving order, drop empty
        seen = set()
        out = []
        for o in origins:
            if o and o not in seen:
                seen.add(o)
                out.append(o)
        return out

    def get_webapp_origin(self) -> str:
        """Origin of WEBAPP_URL — used both for CORS and to derive the bot URL."""
        try:
            parsed = urlparse(self.WEBAPP_URL)
            if parsed.scheme and parsed.netloc:
                return f"{parsed.scheme}://{parsed.netloc}"
        except Exception:
            pass
        return ""

    def get_trusted_proxies(self) -> list:
        raw = os.getenv("TRUSTED_PROXIES", "127.0.0.1,::1")
        return [p.strip() for p in raw.split(",") if p.strip()]

    def get_admin_password(self) -> str:
        """
        Admin bootstrap password. In production a strong explicit value is mandatory —
        otherwise seed_admin refuses to create a default-password admin.
        """
        pw = os.getenv("ADMIN_PASSWORD", "")
        if self.is_production and (not pw or len(pw) < 12 or pw == "admin123"):
            raise RuntimeError(
                "\n\n❌ ADMIN_PASSWORD не задан или слабый (<12 символов)!\n"
                "Установите ADMIN_PASSWORD в .env перед seed_admin в production.\n"
            )
        return pw or "admin123"

    SECRET_KEY: str = os.getenv("SECRET_KEY", "") or ("dev_" + __import__("secrets").token_hex(16))
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = _int("ACCESS_TOKEN_EXPIRE_MINUTES", 60 * 24 * 7)

    BOT_TOKEN: str = os.getenv("BOT_TOKEN", "")
    WEBAPP_URL: str = os.getenv("WEBAPP_URL", "https://localhost/webapp")

    DATABASE_URL: str = os.getenv("DATABASE_URL", "sqlite:///./aml.db")
    REDIS_URL: str = os.getenv("REDIS_URL", "redis://localhost:6379/0")
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")
    # CSP is sent as Content-Security-Policy in production and as
    # Content-Security-Policy-Report-Only elsewhere, so local dev does not get
    # silently broken by it. Set CSP_ENFORCE=false to keep it report-only in prod
    # while tuning, or CSP_ENFORCE=true to enforce in dev.
    CSP_ENFORCE: bool = os.getenv("CSP_ENFORCE", "").lower() in ("1", "true", "yes")

    PRICE_PER_CHECK: float = _float("PRICE_PER_CHECK", 1.0)
    SIGNUP_BONUS: float = _float("SIGNUP_BONUS", 1.0)
    FREE_CHECKS_PER_DAY: int = _int("FREE_CHECKS_PER_DAY", 1)  # trial checks (full product demo)
    USD_RUB_RATE: float = _float("USD_RUB_RATE", 90.0)

    PAYMENT_ADDRESS_ETH: str = os.getenv("PAYMENT_ADDRESS_ETH", "")
    PAYMENT_ADDRESS_TRON: str = os.getenv("PAYMENT_ADDRESS_TRON", "")
    PAYMENT_ADDRESS_BSC: str = os.getenv("PAYMENT_ADDRESS_BSC", "")
    PAYMENT_ADDRESS_SOL: str = os.getenv("PAYMENT_ADDRESS_SOL", "")

    # Deposit pool: start with 1 address; raise DEPOSIT_POOL_SIZE as you add more
    # Comma-separated; first N=DEPOSIT_POOL_SIZE are active, rest = standby
    DEPOSIT_POOL_TRON: str = os.getenv("DEPOSIT_POOL_TRON", "")
    DEPOSIT_POOL_ETH: str = os.getenv("DEPOSIT_POOL_ETH", "")
    DEPOSIT_POOL_BSC: str = os.getenv("DEPOSIT_POOL_BSC", "")
    DEPOSIT_POOL_SOL: str = os.getenv("DEPOSIT_POOL_SOL", "")
    DEPOSIT_POOL_SIZE: int = _int("DEPOSIT_POOL_SIZE", 1)

    TREASURY_ADDRESS_TRON: str = os.getenv("TREASURY_ADDRESS_TRON", "")
    TREASURY_ADDRESS_ETH: str = os.getenv("TREASURY_ADDRESS_ETH", "")
    TREASURY_ADDRESS_BSC: str = os.getenv("TREASURY_ADDRESS_BSC", "")
    TREASURY_ADDRESS_SOL: str = os.getenv("TREASURY_ADDRESS_SOL", "")
    TREASURY_SWEEP_HOUR_UTC: int = _int("TREASURY_SWEEP_HOUR_UTC", 3)
    # Auto HD generation (off until DEPOSIT_HD_MNEMONIC is set securely)
    DEPOSIT_AUTO_GENERATE: bool = os.getenv("DEPOSIT_AUTO_GENERATE", "false").lower() == "true"
    DEPOSIT_HD_MNEMONIC: str = os.getenv("DEPOSIT_HD_MNEMONIC", "")  # never commit
    DEPOSIT_HD_INDEX_TRON: int = _int("DEPOSIT_HD_INDEX_TRON", 0)
    DEPOSIT_HD_INDEX_ETH: int = _int("DEPOSIT_HD_INDEX_ETH", 0)

    # Transactional e-mail for risk alerts (services/email_notify.py).
    # Empty SMTP_HOST = e-mail alerts are off; Telegram keeps working as before.
    SMTP_HOST: str = os.getenv("SMTP_HOST", "")
    SMTP_PORT: int = _int("SMTP_PORT", 587)
    SMTP_USER: str = os.getenv("SMTP_USER", "")
    SMTP_PASSWORD: str = os.getenv("SMTP_PASSWORD", "")
    SMTP_FROM: str = os.getenv("SMTP_FROM", "") or os.getenv("SMTP_USER", "")
    SMTP_STARTTLS: bool = os.getenv("SMTP_STARTTLS", "true").lower() != "false"
    SMTP_TIMEOUT: int = _int("SMTP_TIMEOUT", 15)

    # Wave B: address monitoring recheck interval (default 6h)
    MONITOR_RECHECK_INTERVAL_SECONDS: int = _int("MONITOR_RECHECK_INTERVAL_SECONDS", 21600)
    MONITOR_MAX_PER_USER: int = _int("MONITOR_MAX_PER_USER", 20)
    # Future: YOOKASSA_SHOP_ID, YOOKASSA_SECRET, TBANK_TERMINAL_KEY, etc.

    REFERRER_BONUS_RATE: float = _float("REFERRER_BONUS_RATE", 0.10)
    REFERRED_USER_FIRST_TOPUP_BONUS: float = _float("REFERRED_USER_FIRST_TOPUP_BONUS", 1.0)
    REFERRAL_CHECK_BONUS: float = _float("REFERRAL_CHECK_BONUS", 1.0)

    SENTRY_DSN: str = os.getenv("SENTRY_DSN", "")
    ALLOW_DEV_TELEGRAM_AUTH: bool = os.getenv("ALLOW_DEV_TELEGRAM_AUTH", "false").lower() == "true"

    # Comma-separated: Telegram IDs allowed to use ALLOW_DEV_TELEGRAM_AUTH bypass.
    # Without this, the dev bypass would let anyone sign in as Telegram ID 0.
    ALLOWED_DEV_TELEGRAM_IDS = frozenset({
        t.strip() for t in (os.getenv("DEV_TELEGRAM_ID", "") or "").split(",") if t.strip()
    })

    # Rate limits (per client IP unless stated otherwise)
    RATE_LIMIT_AUTH = os.getenv("RATE_LIMIT_AUTH", "10/minute")
    RATE_LIMIT_REGISTER = os.getenv("RATE_LIMIT_REGISTER", "5/hour")
    RATE_LIMIT_CHECK = os.getenv("RATE_LIMIT_CHECK", "30/minute")
    RATE_LIMIT_CHECK_FREE = os.getenv("RATE_LIMIT_CHECK_FREE", "10/minute")
    RATE_LIMIT_API_CHECK = os.getenv("RATE_LIMIT_API_CHECK", "60/minute")
    RATE_LIMIT_PAYMENT = os.getenv("RATE_LIMIT_PAYMENT", "15/minute")
    RATE_LIMIT_REPORT = os.getenv("RATE_LIMIT_REPORT", "10/minute")
    RATE_LIMIT_VERIFY = os.getenv("RATE_LIMIT_VERIFY", "60/minute")

    # Weekly referral ceiling (anti-farming). 0 = no new referral bonuses.
    REFERRAL_MAX_BONUS_TOTAL: float = _float("REFERRAL_MAX_BONUS_TOTAL", 5.0)

    ALLOWED_CHAINS = frozenset({"ETH", "TRON", "BTC", "BSC", "TON", "SOL"})

    # Packages v2: $1 single · 10@$7 ($0.70) · 20@$10 ($0.50)
    PACKAGES = {
        "pack_10": {"checks": 10, "price": 7.0, "label": "10 проверок ($0.70/чек)", "badge": "Выгода 30%"},
        "pack_20": {"checks": 20, "price": 10.0, "label": "20 проверок ($0.50/чек)", "badge": "ХИТ · +10 за +$3"},
    }

    API_PLANS = {
        "api_starter": {"price": 49.0, "quota": 500, "label": "API Starter"},
        "api_pro": {"price": 199.0, "quota": 3000, "label": "API Pro"},
    }
    VERIFY_BASE_URL: str = os.getenv("VERIFY_BASE_URL", "https://verify.amlguard.io/p")

    # OTC subscription plan — used by billing.apply_otc_subscription()
    OTC_SUBSCRIPTION: dict = {
        "days": _int("OTC_SUB_DAYS", 30),
        "checks_per_month": _int("OTC_SUB_CHECKS_PER_MONTH", 100),
        "price": _float("OTC_SUB_PRICE", 49.0),
        "label": "OTC Monthly",
    }


@lru_cache()
def get_settings() -> Settings:
    return Settings()
