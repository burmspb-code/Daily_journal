# Деплой и почта

## VPS

- Публичный адрес: `194.58.223.7`. Прямой вход по SSH `root@194.58.223.7 -p 2222` с 08.12.2026 не работает (tcp timeout).
- Рабочий вход (с 08.12.2026): через Tailscale, `ssh -p 2222 root@100.75.85.13`, ключ `~/.ssh/id_ed25519`. Узел `vps-alarm`; `mib` (`100.104.189.111`) — другой сервер, проекта там нет.
- Каталог проекта: `/opt/daily_journal`.
- Compose: `docker compose -f docker-compose.prod.yml ...`; сервисы `web`, `celery`, `celery-beat`, `redis`.
- nginx: `server_name 194.58.223.7`; сертификат Let's Encrypt только на IP, отдельного домена у приложения нет.

## База данных на VPS

- PostgreSQL 16 (`postgresql@16-main.service`) работает на хосте и слушает только `127.0.0.1:5432` и `172.17.0.1:5432` (шлюз Docker). `pg_hba.conf` пускает `172.17.0.0/16` и `172.18.0.0/16`; снаружи порт закрыт (UFW).
- Контейнеры обращаются к БД через `DB_HOST=172.17.0.1` (шлюз Docker) и `DB_PORT=5432`. Оба значения **жёстко заданы в `docker-compose.prod.yml`** в секции `environment` для `web`, `celery` и `celery-beat`: `environment` имеет приоритет над `env_file`, поэтому старое значение `DB_PORT=5433` из `.env` не может сломать деплой.
- CI при каждом деплое копирует `docker-compose.prod.yml` на VPS, так что исправление порта в репозитории автоматически попадёт на сервер.
- Если `migrate` при старте `web` падает с `connection ... port 5432 failed`, проверять надо кластер (`pg_lsclusters`, `ss -lntp | grep 5432`), а не файл миграций.

## Почта

- `EMAIL_BACKEND = django.core.mail.backends.smtp.EmailBackend`.
- `EMAIL_HOST = smtp.yandex.ru`, `EMAIL_PORT = 465`, `EMAIL_USE_SSL = True`, `EMAIL_TIMEOUT = 15`.
- Отправитель `mib.dev@yandex.ru`; пароль приложения задан в `/opt/daily_journal/.env`.
- `django-anymail` в образе не установлен, переменные Brevo кодом не используются.
- Задеплоенный образ: `ghcr.io/burmspb-code/daily_journal:latest`, image ID `ba779bea2428`.

## Push-уведомления через RuStore

- Канал `rustore` использует FCM-совместимый API `vkpns.rustore.ru`; новой зависимости нет, запросы идут через `requests` (HTTPS 443).
- В консоли RuStore: **Инструменты → push-уведомления → Проекты**; оттуда берутся `RUSTORE_PROJECT_ID` (ID проекта) и `RUSTORE_SERVICE_TOKEN` (S2S-токен, до 5 токенов на проект).
- Переменные задаются в `/opt/daily_journal/.env` (или через CI/CD), в git не коммитятся:
  - `RUSTORE_PROJECT_ID=...`
  - `RUSTORE_SERVICE_TOKEN=...`
  - `RUSTORE_PUSH_TTL=1h` — время жизни недоставленного пуша; без поля RuStore хранит сообщение до 4 недель.
- Мобильное приложение регистрирует push-токен через `POST /users/api/v1/fcm-token/` с JWT; у пользователя должен быть включён флаг `fcm_notifications` (`PATCH /users/api/v1/me/`).
- Smoke-проверка перед проверкой бэкенда: консоль RuStore → проект → вкладка «Тестовые уведомления» → вставить push-токен устройства и отправить тестовый пуш.
- После деплоя: применить миграции, рестарт `web`/`celery`/`celery-beat`, дождаться напоминания и проверить в БД запись `NotificationAttempt(channel="rustore", status="sent")`. Ошибки 400/404 деактивируют соответствующий `RustoreDevice`; 429/5xx ретраятся Celery.

## Диагностика от 24.11.2026

- В логах `web` и `celery`: `OSError: [Errno 101] Network is unreachable` при подключении к `smtp.yandex.ru:465`.
- `nc -vz -w 5 smtp.yandex.ru 465` и `:587` — timeout; `yandex.ru:443` — succeeded.
- `ufw`: `OUTPUT ACCEPT`, локальный фаервол ни при чём.
- Вывод: AdminVPS блокирует исходящие SMTP-порты в локации Польша (по их базе знаний: 25, 2525, 110, 143, 465, 587, 993, 995 и 22).

## Тикет AdminVPS

- Тикет №679205: `https://my.adminvps.ru/viewticket.php?tid=679205&c=5qaADIvM`.
- Запрос: открыть исходящие TCP 465 (основной) и 587 (резервный) для `194.58.223.7`.
- Support ответил нерелевантным шаблоном про TLS 1.3 / TCP 443; отправлен повторный ответ с просьбой передать тикет администратору.
- Ждём ответа. Код и `.env` трогать не нужно.

## Проверка после открытия портов

Сначала на хосте VPS (в образе `python:3.14-slim` утилиты `nc` нет):

```bash
nc -vz -w 5 smtp.yandex.ru 465
```

Затем внутри контейнера `web` — команда `check_smtp` из репозитория:

```bash
cd /opt/daily_journal
docker compose -f docker-compose.prod.yml exec -T web \
  python manage.py check_smtp --to burmspb@gmail.com
```

Команда по шагам печатает настройки (без пароля), DNS, TCP, SSL/логин и результат `send_mail`.
`send_mail` должен вернуть `1`. Флаг `--no-send` позволяет проверить соединение и авторизацию,
не отправляя письмо. Затем повторить регистрацию и повторную отправку ссылки активации.

Если образ ещё не пересобран с новой командой, скопируйте файл в работающий контейнер:

```bash
docker compose -f docker-compose.prod.yml cp \
  users/management/commands/check_smtp.py \
  web:/app/users/management/commands/check_smtp.py
```

Проверка без правки репозитория — через heredoc внутри контейнера:

```bash
docker compose -f docker-compose.prod.yml exec -T web python - <<'PY'
import os
import smtplib
import socket

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django

django.setup()
from django.conf import settings
from django.core.mail import send_mail

host, port, timeout = settings.EMAIL_HOST, settings.EMAIL_PORT, settings.EMAIL_TIMEOUT
print(f"SMTP: {host}:{port}, SSL={settings.EMAIL_USE_SSL}, timeout={timeout}")
print("DNS:", sorted({x[4][0] for x in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}))
with socket.create_connection((host, port), timeout=timeout):
    print("TCP: OK")
with smtplib.SMTP_SSL(host, port, timeout=timeout) as smtp:
    smtp.login(settings.EMAIL_HOST_USER, settings.EMAIL_HOST_PASSWORD)
    print("LOGIN: OK")
print("send_mail:", send_mail(
    "SMTP test", "test", settings.DEFAULT_FROM_EMAIL,
    ["burmspb@gmail.com"], fail_silently=False,
))
PY
```

## Побочное, не связанное с почтой

В логах `web` встречается `Invalid HTTP_HOST header: 'cloudflare.com'` / `DisallowedHost` — не влияет на отправку почты.
