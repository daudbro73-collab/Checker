# 🚀 AML Guard — Руководство по развертыванию

## Быстрый чек-лист

- [ ] Купить VPS (Ubuntu 22.04)
- [ ] Купить домен
- [ ] Настроить DNS (A-запись → IP сервера)
- [ ] Загрузить проект на сервер
- [ ] Запустить Docker
- [ ] Настроить Nginx + SSL
- [ ] Запустить Telegram бота

---

## 0. Секреты (.env)

Скопируйте `.env.example` → `.env` и заполните:

- `SECRET_KEY` — новый длинный random
- `BOT_TOKEN` — новый токен от @BotFather (старый в git считать скомпрометированным)
- `WEBAPP_URL` — `https://your-domain.com/webapp`
- `PAYMENT_ADDRESS_TRON` / `PAYMENT_ADDRESS_ETH` / `PAYMENT_ADDRESS_BSC` / `PAYMENT_ADDRESS_SOL`
- `TREASURY_ADDRESS_*` — чистые холодные кошельки для вывода средств
- `DATABASE_URL` / `REDIS_URL` (compose задаёт сам)
- `TRONGRID_API_KEY` (рекомендуется для TronGrid Pro)
- `SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` / `SMTP_PASSWORD` / `SMTP_FROM` — **опционально**.
  Без `SMTP_HOST` e-mail-алертов нет, работает только Telegram. Почта включается
  отдельно для каждого монитора (`notify_email`), существующие мониторы не
  начинают получать письма сами.
- `TRUSTED_PROXIES` — адреса, от которых принимается `X-Forwarded-For`. По умолчанию
  `127.0.0.1,::1,172.16.0.0/12`: nginx с хоста заходит в контейнер с адреса
  docker-моста (`172.17.0.1`), а не с loopback. Если перед приложением стоит свой
  прокси или CDN — перечислите **его** диапазоны. `0.0.0.0/0` ставить нельзя:
  тогда клиент подделает IP и получит свой лимит запросов на каждый запрос.

## 1. Покупка сервера (VPS)


Нужен VPS с **Ubuntu 22.04 LTS**, минимум **1 CPU / 1 GB RAM**.

| Провайдер | Цена | Плюсы |
|-----------|------|-------|
| **Hetzner** (CPX11) | ~5€/мес | Лучшее цена/качество, ЕС |
| **Aeza** | ~300₽/мес | Принимает карты РФ |
| **DigitalOcean** | $6/мес | Классика, хорошие гайды |

После покупки вы получите **IP-адрес** и **пароль root**.

---

## 2. Покупка домена

Рекомендуемые домены:
- `amlguard.io` / `amlguard.pro` / `aml-check.io`
- Покупайте на **Namecheap**, **Reg.ru** или **GoDaddy**

### Настройка DNS

Зайдите в DNS-панель домена и создайте **A-запись**:

| Type | Host | Value |
|------|------|-------|
| A | @ | `ВАШ_IP_СЕРВЕРА` |
| A | www | `ВАШ_IP_СЕРВЕРА` |

⏰ DNS обновляется за 5-30 минут.

---

## 3. Подготовка сервера

```bash
# Подключаемся к серверу
ssh root@ВАШ_IP

# Обновляем систему + ставим Docker
apt update && apt upgrade -y
apt install docker.io docker-compose nginx certbot python3-certbot-nginx -y
```

---

## 4. Загрузка проекта

**На вашем Mac** (новая вкладка терминала):

```bash
cd /Users/rustamberheev/Desktop/AML

# Загружаем архив на сервер
scp aml_deploy.tar.gz root@ВАШ_IP:~/
```

---

## 5. Запуск!

**На сервере:**

```bash
cd ~
tar -xzf aml_deploy.tar.gz
cp .env.example .env   # заполните секреты
docker-compose up -d --build
```

Сервисы: `aml-backend`, `aml-worker` (OFAC/labels sync), `aml-bot`, `postgres`, `redis`.

Проверка: `curl http://localhost:8000/health`

---

## 6. Настройка домена + HTTPS

### Nginx конфигурация

```bash
nano /etc/nginx/sites-available/aml
```

Вставить (замените `your-domain.com`):

```nginx
server {
    server_name your-domain.com www.your-domain.com;

    location / {
        proxy_pass http://localhost:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    # Увеличенный таймаут для анализа
    proxy_read_timeout 30s;
    proxy_connect_timeout 10s;
}
```

Сохранить: `Ctrl+X` → `Y` → `Enter`

> **Про реальный IP.** Nginx с хоста подключается к контейнеру через docker-мост,
> поэтому TCP-пир — `172.17.0.1`, а не `127.0.0.1`. Приложение верит
> `X-Forwarded-For` / `X-Real-IP` только от адресов из `TRUSTED_PROXIES`
> (в `docker-compose.yml` по умолчанию `127.0.0.1,::1,172.16.0.0/12`).
> Если список сузить до loopback, все запросы будут выглядеть как один клиент и
> лимит «10 проверок в минуту на IP» превратится в 10 в минуту на весь сервис.
> Проверить, что приложение видит свой список:
>
> ```bash
> docker-compose exec aml-backend printenv TRUSTED_PROXIES
> ```

```bash
# Включаем сайт
ln -s /etc/nginx/sites-available/aml /etc/nginx/sites-enabled/
rm -f /etc/nginx/sites-enabled/default
nginx -t && systemctl restart nginx

# Получаем SSL-сертификат (бесплатно!)
certbot --nginx -d your-domain.com -d www.your-domain.com
```

✅ **Готово!** Сайт доступен по `https://your-domain.com`

---

## 7. Telegram бот

Бот поднимается сервисом `aml-bot` в compose (нужны `BOT_TOKEN` и `WEBAPP_URL` в `.env`).

Отдельный `docker exec` больше не нужен.

---

## 8. Интеграция с ON Messenger

Просто добавьте ссылку `https://your-domain.com` в мессенджер:
- Кнопка "AML Check" в настройках кошелька
- Баннер в чате при получении крипто-перевода
- Раздел "Безопасность" в профиле

---

## Полезные команды

```bash
# Логи
docker-compose logs -f

# Перезапуск
docker-compose restart

# Обновление (загрузить новый архив и пересобрать)
docker-compose down
docker-compose up -d --build

# Статус
docker ps

# Здоровье (503 — база недоступна; "degraded" в теле — санкционные списки старше недели)
curl -sS http://localhost:8000/health | head -c 400

# Отдельные healthcheck'и воркера и бота (те же, что использует docker)
docker-compose exec aml-worker python healthcheck_worker.py
docker-compose exec aml-bot python healthcheck_bot.py
```
