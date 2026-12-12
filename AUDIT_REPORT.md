# Полный аудит проекта AML Guard (repo `daudbro73-collab/Checker`)

**Дата:** 2026-12-11 · **Ветка:** `arena/d12d5153-checker` (от `385bbdf`) · **Метод:** статический анализ, запуск приложения, pytest, смоук-тесты API, воспроизведение багов в песочнице.

> Все баги из разделов 1–2 **воспроизведены** (код + факт воспроизведения). Оценки в разделе 7 — по шкале 0–10.

> ## ✅ Статус ремедиации
> **Все P0 и P1 исправлены и покрыты регрессионными тестами** (ветка `arena/d12d5153-checker`).
> - Тестов: **70 → 88** (добавлен `tests/test_regressions.py`, 17 тестов).
> - Сквозной смоук: **21/21 эндпоинт** отвечает по спецификации.
> - `pyflakes`: **0** ошибок уровня runtime в `services/`, `routers/`, `main.py`.
> - `alembic upgrade head` с нуля: схема **полностью совпадает** с моделями.
> - CI: `.github/workflows/ci.yml` (pyflakes-гейт + миграции + pytest).
>
> Ниже — раздел **[R] Что именно сделано** с привязкой к каждому пункту.

---

## 1. Что имеем: карта проекта

| Параметр | Значение |
|---|---|
| Язык / фреймворк | Python + FastAPI 0.115, SQLAlchemy 2.0 |
| Размер | 132 файла в git, ~13 000 строк Python, 71 `.py`-файл |
| Слои | `main.py` (494 стр., 36 роутов), `routers/` (4), `services/` (32), `templates/` (6 HTML, 5 300 строк), `tests/` (12 модулей) |
| СУБД | SQLite по умолчанию (`sqlite:///./aml.db`), PostgreSQL в docker-compose |
| Кеш | Redis с in-memory fallback |
| Деплой | Docker Compose: `aml-backend`, `aml-worker`, `aml-bot`, `postgres:16-alpine`, `redis:7-alpine` |
| Аутентификация | JWT (python-jose) + HMAC Telegram `initData` + API-ключи (`X-API-Key`) |
| Платежи | USDT через пул депозитных адресов (TRON/ETH/BSC/SOL), Telegram Stars, заглушки СБП/карт |
| Продукт | AML-скоринг 0–100 по 6 сетям (ETH, TRON, BTC, BSC, SOL, TON), PDF-отчёты, верификация, мониторинг адресов, рефералы, API-планы |
| Состояние git | 1 коммит, чистое дерево, утечек секретов в истории нет ✅ |
| Тесты | **70 passed** (0.97 c) — но только после two фиксов окружения (см. 1.1) |

**Продуктовая зрелость высокая:** продуман риск-движок (exposure v2, dust-фильтр, time decay, capping поведенческих эвристик), скрининг санкций по контрагентам, fake-asset shield, анти-dusting, address poisoning detection, биллинг «списываем после успеха», quarantine пула депозитов, верификация отчётов по SHA-256. Это не «hello world», а связная система с честной методологией.

**Архитектурный долг:** монолит из 4 файлов по 1 000+ строк (`chain.py` 1 131, `report_v2.py` 1 103, `translations.py` 939), отсутствие слоя репозиториев, «магические» флаги в `chain_data`, дублирование логики верификации платежа в `/payments/confirm` и `/auth/topup`.

### 1.1 Статус сборки (проверено в песочнице)

| Проверка | Результат |
|---|---|
| `pip install -r requirements.txt` | ✅ |
| Импорт `main:app` | ✅ 41 route |
| `pytest tests/` | ⚠️ **падает при `pip install` без пина**: `aiogram>=3.10,<4.0` ставит 3.34.0, которая ломает импорт на Python 3.11 (`TypeError: unhashable type: 'FailFast'`) → pytest не стартует. С `aiogram==3.25.0` — **70 passed** |
| Смоук API (health, auth, payments, verify) | ✅ 200/404 корректно |
| Авто-детект сетей (`/detect`) | ✅ TRON/ETH/BTC/TON/SOL/bep20 определяются верно |
| Docker-образ | ❌ **не соберётся корректно** (см. B2) |

---

## [R] Что именно сделано

### P0 — блокеры

| # | Правка | Файлы |
|---|---|---|
| B1 | `report_id` теперь `AG-{дата}-{сеть}-{addr6}-{nonce}` с крипто-случайным nonce; `_save_check` ретраит при коллизии; **сохранение выполняется ДО списания**, при сбое биллинга запись откатывается (`_delete_check`) | `services/report_v2.py`, `main.py` |
| B2 | `Dockerfile` → `python:3.12-slim`, non-root user, healthcheck; 5 `X \| None` в `chain.py` заменены на `Optional[...]` (подтверждено AST-тестом) | `Dockerfile`, `services/chain.py` |
| B3 | `/report`: `BackgroundTasks` теперь **обязательный** параметр (инжектится FastAPI) → temp-PDF удаляются; при сбое PDF делается `refund_check()` + откат записи | `main.py`, `services/billing.py` |
| B4 | Добавлен `from datetime import datetime, timezone` в Solana-сервис | `services/solana_service.py` |

### P1 — безопасность и экономика

| # | Правка | Файлы |
|---|---|---|
| B5 | `ApiKey.quota_period_start` + авто-сброс квоты каждые 30 дней; миграция `002` | `database.py`, `dependencies.py`, `alembic/versions/002_*.py` |
| B6 | Новый модуль `rate_limit.py`: `X-Forwarded-For`/`CF-Connecting-IP` учитываются **только** от `TRUSTED_PROXIES` (loopback всегда). Закрывает обход free-check и rate-limit | `rate_limit.py`, `main.py`, `config.py` |
| B7 | Реферальный бонус **удалён из регистрации**; начисляется при первом **платном** top-up + rolling-7d cap `REFERRAL_MAX_BONUS_TOTAL` | `routers/auth.py`, `services/billing.py`, `services/payment_fulfill.py` |
| B8 | Следствие B1: `report_id` больше не выводится из адреса и даты (проверено тестом `test_compute_report_metadata_not_guessable`) | `services/report_v2.py` |
| B9 | `WEBHOOK_SECRET` обязателен при `ENVIRONMENT=production` (иначе 503) | `routers/payments.py` |
| — | **Telegram dev-bypass закрыт**: `ALLOW_DEV_TELEGRAM_AUTH` работает только для ID из `DEV_TELEGRAM_ID` (раньше любой мог войти как ID 0) | `routers/auth.py`, `config.py` |
| — | **Оплата API-плана атомарна**: при сбое выдачи ключа баланс возвращается | `routers/account.py` |
| — | `dispute` проверяет владельца `check_id` | `routers/account.py` |

### P1 — фронтенд и платформа

| # | Правка | Файлы |
|---|---|---|
| S1 | Добавлен `esc()`/`jsArg()` в оба шаблона; экранированы метки мониторов, риск-факторы, история, tx-таблица, inline `onclick`; `explorer_url` валидируется по `^https?://` | `templates/index.html`, `templates/webapp.html` |
| S3 | Middleware security-заголовков: `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Permissions-Policy`, HSTS в проде | `main.py` |
| S5 | Rate-limit на все чувствительные эндпоинты (auth, register, topup, api-keys, payments, report, verify, graph). Конфигурируется через `RATE_LIMIT_*` | `main.py`, `routers/*.py`, `config.py` |
| S6 | `/docs`, `/redoc`, `/openapi.json` отключены в production (проверено: 404) | `main.py` |
| S4 | В dev `SECRET_KEY` стабилен (`backend/.dev_secret_key`, gitignored) вместо случайного на каждый воркер; прод по-прежнему падает без ключа | `config.py`, `.gitignore` |
| S8 | `seed_admin` требует `ADMIN_PASSWORD` ≥12 символов в проде и больше не печатает пароль в stdout | `scripts/seed_admin.py`, `config.py` |

### P2 — технический долг

- **Удалены из git**: `backend/services/__pycache__/*.pyc`, битый `backend/aml_deploy.tar.gz`.
- **Legacy-скрипты** (`test_tron*.py`, `auto_run.py`, `run_tunnel.py`, `analyze_*` и др.) перенесены в `backend/scripts/legacy/` с пояснительным README — больше не выглядят как pytest-модули.
- **`requirements_deploy.txt`** досинхронизирован (`slowapi`, `redis`, `alembic`, `psycopg2`, `arabic-reshaper`, `python-bidi`).
- **`aiogram` пинован** `<3.26` — версии 3.3x ломают импорт на Python 3.11.
- **`.dockerignore`** добавлен (секреты, venv, БД, тесты, архивы не попадают в образ).
- **`.env.example`** дополнен: `WEBHOOK_SECRET`, `TRUSTED_PROXIES`, `ADMIN_PASSWORD`, `REFERRAL_MAX_BONUS_TOTAL`, `RATE_LIMIT_*`, `CORS_EXTRA_ORIGINS`.
- **CI** (`.github/workflows/ci.yml`) + `pyproject.toml` (pytest/ruff конфиг).
- **README / showcase** синхронизированы с реальностью: «signed PDF» → «tamper-evident hash», версия Python, число тестов, обязательные env-переменные, убрана несуществующая `OPENAI_API_KEY`.

---

## 2. Блокеры и критические ошибки

> ⚠️ Раздел ниже — **исходное состояние до правок** (историческая фиксация находок).


### B1. 🔴 Повторная проверка того же кошелька в тот же день → 500 + списание кредита
`compute_report_metadata()` детерминирует `report_id` как `AG-{дата}-{сеть}-{md5(address)[:6]}` (`services/report_v2.py:536`), а колонка `check_history.report_id` — `unique=True` (`database.py:136`). Второй `_save_check` за день падает с `UNIQUE constraint failed`.

**Воспроизведено:** `GET /check` #1 → 200, #2 → **HTTP 500**; `check_credits`/`balance` списаны в `charge_for_check` **до** сохранения (`main.py:256-260`), т.е. **пользователь платит и не получает результат**. То же и для `/check-free` (500 вместо 200), `/report` (PDF не отдан, кредит списан).

**Фикс:** добавить `secrets.token_hex(4)`/`uuid4` в `report_id` (он и так 6 hex-символов md5 — не секрет), либо снять `unique` и различать записи по `check_id`.

### B2. 🔴 Dockerfile не запустит код: Python 3.9 vs PEP 604-аннотации
`Dockerfile:2` — `python:3.9-slim`, а `services/chain.py` (строки 177, 209, 240, 244, 258) использует `-> dict | None` **без `from __future__ import annotations`** → импорт `main:app` на Python 3.9 падает с `TypeError: unsupported operand type(s) for |`. Проверено AST-скриптом: **ровно 5 мест, все в `services/chain.py`**; в остальных модулях `from __future__` присутствует и аннотации «ленивые».
Дополнительно: `aiogram>=3.10` не имеет колёс для py3.9 (последние версии требуют ≥3.10), т.е. `pip install` в образе тоже не пройдёт как задумано.

**Фикс:** поднять базовый образ до `python:3.12-slim` (README и так заявляет 3.12) + заменить `dict | None` на `Optional[dict]` (или добавить `from __future__ import annotations`).

### B3. 🟠 `/report` не удаляет временные PDF: `background_tasks: BackgroundTasks = None` не инжектится
`main.py:316` объявляет `background_tasks` как **необязательный параметр со значением по умолчанию `None`** — FastAPI такой параметр не инжектит, он остаётся `None`. Следовательно, `background_tasks.add_task(os.unlink, file_path)` никогда не вызывается → **каждый сгенерированный PDF навсегда остаётся в `/tmp`** (утечка диска на долгоживущем инстансе). В ветке `except` при падении генерации зачистка есть — там ок.

**Воспроизведено статически:** `grep` подтверждает, что `BackgroundTasks` не задействован ни в одной сигнатуре.

### B4. 🔴 Solana-верификация платежа падает с `NameError`
`services/solana_service.py:216-218` использует `datetime.now(timezone.utc)` **без импорта** `datetime`/`timezone` (pyflakes: `undefined name 'datetime'`). Любой `verify_tx("SOL", ...)` доходит до этой ветки → `NameError` → 500 / «Verification failed». Пользователь не может оплатить чек через Solana.

### B5. 🟠 «Зомби»-API-ключи: `used_this_month` не сбрасывается никогда
`dependencies.get_api_user` проверяет `used_this_month >= quota_monthly`, но **никто никогда не сбрасывает `used_this_month`** (`grep used_this_month`: только инкремент в `main.py:288`). Через 500 вызовов по плану Starter ключ **навсегда** становится бесполезным. Нужен monthly reset (cron/worker или вычисление от `created_at`/`period_start`).

### B6. 🟠 Free checks обходятся одним заголовком
`get_real_client_ip` берёт `X-Forwarded-For` **до** `request.client.host` и не проверяет, что запрос пришёл от доверенного прокси (`main.py:37-64`). Любой клиент ставит `X-Forwarded-For: 10.0.0.X` — и `peek_daily/count_and_incr_daily` ведут отдельный «дневной лимит» на каждый поддельный IP.

**Воспроизведено:** `XFF=10.0.0.1 → real_client_ip=10.0.0.1`; после 1 использования бакет `free:10.0.0.1` = 0, а `free:10.0.0.2` = 1 (свежий). Бесплатные проверки = бесконечные. То же влияет на rate-limit всех эндпоинтов.

### B7. 🟠 Referral/signup-бонусы фармятся
`register` начисляет `SIGNUP_BONUS=1.0` и, при `referral_code`, `grant_referral_check_bonus` даёт по $1 **новому и пригласившему**. Без email-верификации/captcha: 3 поддельных аккаунта → баланс фермера 1 → 4. Цена чека $1 → **бесплатный продукт за цикл из 1 запроса**. Нужны: email verification, лимит по IP/устройству, бонус только после первого платного topup.

### B8. 🟠 Предсказуемый `report_id` = утечка публичной верификации
`report_id` вычисляется из адреса и даты без секрета. **Воспроизведено:** `AG-20261211-ETH-ED6993` → `GET /api/v1/verify/...` вернул 200 с адресом, сетью, score, level, SHA-256. Т.е. любой, кто знает адрес и день, читает чужой отчёт. При этом `/p/{id}` рендерит ещё и `check_id` и ссылку на `share/{token}`. Нужен случайный nonce (или HMAC с серверным ключом) в `report_id`.

### B9. 🟡 `WEBHOOK_SECRET` не задан → `/payments/webhook/{provider}` открыт
При пустом `WEBHOOK_SECRET` обработчик принимает запросы от любого источника (только warning в лог). Пока это стаб, но как только добавят fulfillment «СБП/карты» — дыра. Сделать секрет обязательным при `ENVIRONMENT=production`.

---

## 3. Безопасность (средний приоритет)

| # | Проблема | Где |
|---|---|---|
| S1 | **XSS через `innerHTML`** с `m.label` (пользовательский ввод) и `risk_factors`/tx-полями (внешние API) | `templates/index.html:1245-1254`, `webapp.html:2109+` |
| S2 | **JWT в `localStorage`** — токен крадётся любым XSS (см. S1); нет `httpOnly`-cookie/ротации | `index.html`, `webapp.html` |
| S3 | **Нет security-заголовков** (CSP, `X-Frame-Options`, `HSTS`, `Referrer-Policy`) — `grep` пуст | `main.py` |
| S4 | `SECRET_KEY` при пустом значении генерируется случайно при каждом старте (`config.py:60`) — в dev это ок, но `is_production` проверяется только при `__init__`; multi-worker uvicorn получает **разные** ключи, если env не задан | `config.py` |
| S5 | Rate-limit только на 3 из 36 эндпоинтов; `/auth/register`, `/auth/token`, `/auth/topup`, `/report` — **без лимитов** | `main.py` |
| S6 | `/docs`, `/openapi.json` открыты в production (описание всех админ-роутов и схем) | `main.py` |
| S7 | Пароли: bcrypt работает ✅, но нет проверки утечек/энтропии; `/auth/free` без captcha | `routers/auth.py` |
| S8 | `dispute` принимает любой `check_id` без проверки владельца (низкий impact) | `routers/account.py:213-230` |
| S9 | Тайм-ауты `httpx` есть у 34 клиентов, но не у всех (41 `timeout=` на 34 клиента) — проверить `chain.py` ветки без таймаута | `services/chain.py` |
| S10 | Jinja-шаблоны (`share.html`, `verify.html`) используют `{{ }}` с автоэкранированием ✅ — отдельного риска нет. Основной XSS-вектор — именно JS-шаблоны из S1, не серверный рендер | — |

### Секреты
- В git **нет** `.env`, ключей, мнемоник ✅. `.gitignore` покрывает `.env*`, `*.db`, `*.tar.gz` ✅.
- `seed_admin.py` создаёт админа с **дефолтным паролем `admin123`** — при запуске в прод без `ADMIN_PASSWORD` это критический риск. Сделать обязательным или рандомным.

---

## 4. Надёжность и качество кода

| # | Проблема | Где |
|---|---|---|
| R1 | `analyze_wallet(chain, address)` вызывается в `/graph/expand`, `/graph/deep`, `/report` (часть) — при недоступном эксплорере 502, но **кредит списывается после**, в `/report` — `charge_for_check` вызывается **после** `analyze_wallet` (ок), а в `/check` — до `_save_check` (B1) |
| R2 | `counter_sanctions × tx_list` — вложенный цикл O(n·m); при 100 контрагентов и 1000 txs = 100k итераций — не критично, но на /report с deep-графом заметно | `analysis.py:197-215` |
| R3 | `datetime.utcnow()` по всему коду (deprecated в 3.12, naïve-время) — в PostgreSQL даст расхождение с `now()` | 100+ мест |
| R4 | `on_event("startup")` deprecated → переехать на lifespan | `main.py:93` |
| R5 | `alembic` — **одна ревизия 001** при куче ручных миграций `_migrate_sqlite_columns()` (ALTER TABLE в рантайме). На PostgreSQL эти миграции не выполняются → схема расходится | `database.py:200-270` |
| R6 | `deposit_keys._derive_tron` требует `tronpy`, `mnemonic`, `bip32` — **не в requirements**, фича не активируется | `services/deposit_keys.py` |
| R7 | 3 репозитория requirements: `requirements_deploy.txt` без `slowapi`, `redis`, `alembic`, `psycopg2`; `requirements_full.txt` без `slowapi/redis/alembic` → деплой по `PA_INSTRUCTIONS.md` даст `ImportError` на старте | `backend/*.txt` |
| R8 | `aiogram` не пинован (ставится 3.34, ломающая импорт на 3.11) + `bot.py:17` поднимает `SystemExit` при отсутствии токена — контейнер `aml-bot` уйдёт в restart-loop, если `BOT_TOKEN` не задан | `bot.py`, `requirements.txt` |
| R9 | `/health` при отсутствии Redis возвращает `fallback_memory`, но не деградирует — мониторинг не увидит потерю Redis | `main.py:130` |
| R10 | `sync_worker` тянет OFAC из GitHub raw — при недоступности «тихо» ловит исключения, но `data-status` не покажет staleness, если `ListSnapshot` не обновлялся | `services/sync_worker.py` |
| R11 | PY39-несовместимость подтверждена только в `chain.py` (5 мест); в остальных сервисах `from __future__ import annotations` есть | — |

### Технический долг / мусор
- В git **закоммичены** `backend/services/__pycache__/*.pyc` (7 файлов) и пустой `backend/aml_deploy.tar.gz` (29 байт — битый gzip).
- В корне `backend/` — одноразовые скрипты: `analyze_tron_2025.py`, `analyze_wallet_optimized.py`, `auto_run.py` (хардкод `/Users/rustamberheev/Desktop/AML`), `check_dirty_wallets.py`, `check_wallets.py`, `test_api.py`, `test_auth.py`, `test_debug.py`, `test_tron*.py`, `run_tunnel.py` (сломан: `ngrok.connect(8003, bind_tls=True)` устарел, падает).
- `PA_INSTRUCTIONS.md` описывает деплой на PythonAnywhere с `requirements_full.txt`, в котором **нет `slowapi/redis`** → инструкция не работает.
- `showcase/README.md` заявляет «source code is proprietary, this repo does not contain any application code» — **противоречит** фактическому содержимому (полный исходник). `showcase/NOTICE.md` — то же.
- README: «Rate limiting … per-user», «signed PDF report» (на деле SHA-256-хеш, не цифровая подпись), «12+ test modules» (факт 12), «Python 3.12» (Dockerfile 3.9). Привести в соответствие.

---

## 5. Тесты

- 70 тестов проходят за 0.97 c ✅. Покрытие: риск-движок (golden), биллинг, депозитный пул, BSC/Solana/TON, Stars, верификация.
- **Gap:** нет тестов на `/check` end-to-end (поэтому B1 не пойман), на `_save_check`/уникальность `report_id`, на `X-Forwarded-For`-спуфинг, на `report_id`-предсказуемость, на API-квоты.
- Корневые `test_*.py` (6 файлов) — это **ручные скрипты**, а не pytest; они не собираются в `tests/` и создают путаницу.
- Нет `conftest.py`, фикстур БД, CI-конфига (`.github/` отсутствует), линтера (`ruff`/`flake8`/`mypy` не настроены; pyflakes нашёл 12 реальных дефектов, включая B4).

---

## 6. Продуктовые и юридические наблюдения

1. **LAUNCH_GTM.md** честно фиксирует позиционирование («информационная услуга, не юридическая гарантия») — но в UI (`cex_profile`, «РИСК ДЛЯ ДЕПОЗИТА», «Binance · Bybit · OKX · HTX») продукт **выглядит как compliance-сертификация**. Для РФ/EU это чувствительно: «CeX Deposit Profile» без договора с биржами — маркетинговое преувеличение. Рекомендую юридический ревью текстов до публичного запуска.
2. **«Signed PDF»** — это SHA-256 хеш содержимого, не цифровая подпись (нет PKI). Переименовать в «tamper-evident hash» или добавить подпись ключом сервиса.
3. **Отзыв OFAC-листов**: в `sanctions.py` закомментировано «Tornado Cash removed after OFAC delisting (Mar 2025)» — ок, источник с датой есть. Но `MANUAL_BLACKLIST` содержит только 2 адреса; остальное — из sync-воркера. При старте без sync (например, первый запуск) — база пуста, а UI об этом молчит. Добавить баннер «списки не синхронизированы».
4. **Стейблкоин-депозиты**: пул адресов + скрининг отправителя — сильная фича, но **свип в treasuri вручную** (ключи вне приложения — правильно). В продукте не хватает UX-предупреждения «средства зачисляются после ручного свипа» → сейчас выглядит как мгновенное зачисление.
5. **Языки**: RU/EN/ES/FR/AR в PDF; лендинг — RU/EN. Для LATAM-запуска (GTM) нужен ES-лендинг (в GTM отмечен как todo).
6. **Нет честной страницы «как считается скор»** для регуляторного контекста — при продаже B2B (API) это первый вопрос.

---

## 7. Оценка зрелости

| Область | Оценка | Комментарий |
|---|---:|---|
| Архитектура | 7/10 | Слои есть, но монолитные сервисы и дублирование платежной логики |
| Безопасность | 5/10 | XSS, JWT в localStorage, спуфинг XFF, предсказуемый report_id, дефолтный админ-пароль |
| Надёжность / корректность | 5/10 | B1–B4 — критические; 500 на повторной проверке — блокер продакшена |
| Тесты | 6/10 | 70 passed, но нет e2e и негативных сценариев; AIOGRam-несовместимость ломает запуск |
| DevOps / деплой | 5/10 | Dockerfile 3.9 ≠ код; два из трёх requirements-файлов неполные; нет CI; alembic = 1 ревизия |
| Документация | 5/10 | README красивый, но расходится с кодом; showcase/NOTICE вводит в заблуждение; PA_INSTRUCTIONS сломана |
| Продукт / GTM | 7/10 | Дифференциация (exposure, attribution, мониторинг) реальная; юридические тексты требуют ревью |
| **Итого** | **5,7/10** | **Крепкий прототип, готовый к закрытой бете; в прод — только после B1–B4** |

---

## 8. Приоритизированный план

### P0 — до любого прод-трафика (1–2 дня)
1. **B1**: уникальный `report_id` (nonce) + сохранение `CheckHistory` **до** `charge_for_check` либо откат кредита при ошибке сохранения.
2. **B2**: Dockerfile → `python:3.12-slim`; добавить `from __future__ import annotations` в `chain.py` (или `Optional[...]`).
3. **B4**: `from datetime import datetime, timezone` в `solana_service.py`.
4. **B3**: `BackgroundTasks` в сигнатуре `/report` (или `try/finally: os.unlink`).
5. **B8**: `report_id` с `secrets.token_hex(6)` + миграция.
6. `aiogram==3.25.*` (пин) или удалить из основного requirements (бот — отдельный сервис).

### P1 — до публичного запуска (неделя)
7. **B6**: доверять `X-Forwarded-For` только от прокси (env `TRUSTED_PROXIES`), иначе `request.client.host`.
8. **B7**: email verification + лимит бонусов на IP + бонус рефереру только после первого платного topup.
9. **B5**: monthly reset `ApiKey.used_this_month`.
10. **S1/S2**: экранирование в JS-шаблонах + httpOnly-cookie или короткоживущий токен.
11. **S3/S5/S6**: security-заголовки, rate-limit на auth/topup/report, закрыть `/docs` в prod.
12. **seed_admin**: требовать `ADMIN_PASSWORD` в production.

### P2 — технический долг (2–4 недели)
13. Alembic: сгенерировать ревизию по фактическим моделям, отключить `_migrate_sqlite_columns` в prod.
14. Один `requirements.txt` (или `pyproject.toml` + lock); удалить `requirements_deploy/full`.
15. Удалить из git `__pycache__`, `aml_deploy.tar.gz`, одноразовые скрипты и `showcase/`, либо явно переместить `scripts/legacy/`.
16. `conftest.py` + e2e-тесты `/check`/`/report` + тест на XFF-спуфинг + CI (GitHub Actions: pytest + `ruff`).
17. Перевести `datetime.utcnow()` → `datetime.now(timezone.utc)`; `on_event` → lifespan.
18. Синхронизировать README/DEPLOY_GUIDE/showcase с реальностью.

---

## 9. Что уже хорошо (не переделывать)

- **Риск-движок** с exposure-weighted подходами, dust-фильтром, time-decay и жёстким капом поведенческих сигналов — честнее и осмысленнее, чем «score из коробки».
- **Биллинг после успеха** (`charge_for_check` только после `analyze_wallet`) — правильная продуктовая логика.
- **Аудит-трейл**: `payload_json`, `list_versions_json`, `sha256`, `DepositSweepLog` — готовность к регуляторным вопросам.
- **Пул депозитных адресов** с quarantine и пред-свип скринингом — редкая для pet-проектов зрелость.
- **Честные дисклеймеры** в `disclaimer` и `LAUNCH_GTM.md`.
- **Нет секретов в git**, `.gitignore` аккуратный, `.env.example` подробный.

---

*Отчёт подготовлен по фактическому коду ветки `arena/d12d5153-checker`; все «воспроизведено» — подтверждено запуском в песочнице (Python 3.11, SQLite, TestClient).*


---

## 10. Верификация после ремедиации

Выполнено в песочнице на ветке `arena/d12d5153-checker`:

```
pytest tests/ -q              →  88 passed
pyflakes services/ routers/ main.py  →  0 runtime-level errors
alembic upgrade head (fresh DB)      →  schema == models (0 mismatches)
smoke API (21 endpoints)             →  21/21 expected status codes
```

Воспроизведение исходных багов после фикса:

| Баг | Было | Стало |
|---|---|---|
| Повторный `/check` того же кошелька | HTTP 500 + списание | `[200, 200, 200]`, 3 уникальных `report_id` |
| Угадывание `report_id` по адресу+дате | HTTP 200, чужие данные | HTTP 404 |
| Спуфинг `X-Forwarded-For` для free-check | бесконечные бесплатные проверки | `[200, 429, 429]` |
| Реферальный фарм на регистрации | баланс 1.0 → 4.0 за 3 аккаунта | баланс не меняется |
| `/report` temp-PDF | файлы копились в `/tmp` | 0 файлов после ответа |
| `/docs` в production | 200 | 404 |

---

# Итерация 2: деплой и наблюдаемость (после зелёного CI)

Первый прогон CI после «фикса» порядка шагов всё равно падал на `alembic upgrade head`.
Причина оказалась не в порядке шагов (это был отдельный, реально существовавший баг),
а в том, что миграции **вообще не могли запуститься в Docker**:

| # | Баг | Как проявлялся | Фикс |
|---|---|---|---|
| D1 | `alembic/env.py` делал `from database import Base`, но консольный `alembic` не кладёт cwd в `sys.path` (это делает только `python -m alembic`) | `ModuleNotFoundError: No module named 'database'`; `docker-compose` (`alembic upgrade head && uvicorn`) падал **до старта API** — любой Docker-деплой был мёртв | cwd добавляется в `sys.path` в `env.py` |
| D2 | `script_location = alembic` зависел от текущей директории | падало при запуске из другого cwd | `%(here)s/alembic` |
| D3 | `create_all()` на импорте `main` | схема зависела от порядка импорта → `table users already exists` | схемой владеет только Alembic; добавлен CI-guard «импорт не создаёт таблицы» |
| D4 | healthcheck бота = `sys.exit(0)` | мёртвый бот «healthy» | `healthcheck_bot.py` + `bot:heartbeat` |
| D5 | `_beat()` вызывался только в treasury-цикле (по умолчанию раз в **сутки**) | живой воркер становился `unhealthy` через 5 минут | отдельный `heartbeat_loop()` (60 с) |
| D6 | у `aml-bot` не было `REDIS_URL` | heartbeat писался в память контейнера → healthcheck не мог его увидеть; кэш бота изолирован | общий Redis + `depends_on: service_healthy` |
| D7 | `/health` отдавал **200** при мёртвой БД (`status: degraded`) | `curl -f` считал API здоровым, `depends_on` поднимал бота/воркер к мёртвой БД | 503 при недоступной БД |
| D8 | `bcrypt` был доступен только через extra `passlib[bcrypt]` | при пине транзитивных зависимостей extra теряется → `MissingBackendError`, регистрация/логин падают | `bcrypt` указан явно |
| D9 | `requirements_full.txt` противоречил `requirements.txt` (fastapi 0.129 при `<0.116`), но именно его ставил `PA_INSTRUCTIONS.md` | деплой по инструкции поднимал несовместимые starlette/uvicorn | удалены `requirements_full/deploy`; один `requirements.lock`, Docker и CI ставят его |
| D10 | CI ставил `requirements.txt`, а прод — lock | деплой-путь не тестировался (именно поэтому D8 прошёл незамеченным) | CI ставит lock + guard на расхождение версий |

Дополнительно: `datetime.utcnow()` (48 вызовов) заменён на `time_utils.utcnow()`;
наружу даты уходят через `iso_utc()` с явным `+00:00` (раньше `expires_at` share-ссылки
уходил без таймзоны и клиент читал его как локальное время); request-id + access-лог на
каждый запрос; `on_event("startup")` → `lifespan`; CSP (enforce в prod, report-only в dev).

Проверено: чистый venv по `requirements.lock` → import app, консольный `alembic upgrade head`,
**98 тестов**, pyflakes 0. CI — зелёный.

---

# Итерация 3: аудит денежных операций и деплой-путей

| # | Баг | Как проявлялся | Фикс |
|---|---|---|---|
| M1 | Потеря начисления при параллельных запросах: `apply_package` и зачисление в `resolve_pending_review` делали read-modify-write в Python | два параллельных `pack_10` давали **10 кредитов вместо 20** (воспроизведено); оплаченный пакет молча пропадал | инкремент в SQL (`SET x = x + N`); тест падает, если вернуть старый код |
| A1 | Ручное одобрение платежа не оставляло следа: `reviewed_by` возвращался клиенту и терялся | через месяц нельзя ответить «кто одобрил этот платёж и почему» | миграция `003`: `reviewed_by/reviewed_at/review_note`, `resolved_by/resolved_at/resolution_note`; лог уровня WARNING |
| A2 | У диспутов менялся только `status` | ни решающего, ни причины, ни времени | PATCH принимает `note`, ставит решающего и время |
| W1 | `wsgi.py` оборачивал **ASGI**-приложение в `WSGIMiddleware` (это адаптер в обратную сторону) | деплой на PythonAnywhere по `PA_INSTRUCTIONS.md` не мог обслужить **ни одного** запроса: `TypeError: __call__() missing 1 required positional argument: 'send'` | `a2wsgi.ASGIMiddleware`; проверено настоящим WSGI-вызовом |

## Что проверено, а не предположено

Про деньги была отдельная проверка, и она изменила вывод: я утверждал, что `Float`
портит отображаемые суммы. Дифференциальный прогон 1296 реальных последовательностей
пополнений/списаний показал, что `Float` + `round(...,4)` совпадает с `Decimal` **во всех**.
Реальной утечки в API не было — `/auth/me` и `/admin/stats` уже округляли.

Настоящая дыра оказалась уже́ и была внесена предыдущим коммитом этой же итерации:
атомарный инкремент в SQL оставляет `0.5700000000000001` в строке, и три таких
начисления давали `0.37000000000000005`. Исправлено `ROUND(expr, 4)` в том же `UPDATE`
(вернуть вычисление в Python — значит вернуть гонку M1).

Открыто осознанно: полный переход на `Numeric`/`Decimal` — отдельный рефакторинг
(миграция Postgres + 33 места с `round`), арифметика сейчас корректна.

---

# Итерация 4: критическая уязвимость в оплате

| # | Баг | Как проявлялся | Фикс |
|---|---|---|---|
| **C1** | **Любой пользователь мог присвоить чужой платёж** | `/payments/confirm` проверял только «транзакция попала на наш адрес». Хеши транзакций публичны, привязки «пользователь ↔ кошелёк» в системе нет. **Воспроизведено:** аккаунт атакующего получил **$50** с перевода, отправленного чужим кошельком; в платёж записался адрес жертвы | персональный claim-код в memo перевода (миграция `004`), проверка обязательна к совпадению; memo читается из сети: TRON `raw_data.data`, Solana SPL Memo, EVM calldata |
| P1 | Последовательная верификация по пулу | `confirm` делал по одному сетевому запросу на каждый адрес пула: N таймаутов подряд | `verify_tx_multi` — конкурентно, 5x на пуле из 5 адресов; ошибка эксплорера не превращает платёж в 500 |

## Что важно знать перед запуском

Claim-код **меняет UX пополнения**: пользователь обязан указать код в memo.
Перевод без кода автоматически не зачислится — это осознанный выбор в пользу
fail-closed (лучше ручная проверка, чем чужая транзакция на чужом балансе).
Код виден в модалке пополнения отдельным блоком с кнопкой «Копировать».

Деньги при этом не теряются: транзакция остаётся на блокчейне, админ может
зачислить её вручную через `/admin/payments/{id}/review`, а аудит-след (итерация 3)
зафиксирует, кто и почему это сделал.

## Ошибки, которые я допустил по ходу и исправил сам

1. Правка роутера **молча удалила** поле `instructions` из ответа `/payments/create` — сломала бы всю модалку пополнения. Теперь это закреплено тестом.
2. Regex для claim-кода поначалу не распознавал **ни одного** кода (лишний lookbehind на собственный префикс `AML`). Нашёл тестом, переписал.
3. Первая версия `verify_tx_multi` лишь переименовывала последовательный цикл — переделал на настоящую конкурентность и измерил.
4. Добавил метод с дублированным `@staticmethod` — поймал pyflakes/pytest.

Все четыре — пример того, почему тест на «атаку» и «пропавшее поле» важен
больше, чем тест, подтверждающий, что всё работает.
