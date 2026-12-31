# Деплой и почта

## VPS

- Публичный адрес: `194.58.223.7`. Прямой вход по SSH `root@194.58.223.7 -p 2222` с 08.12.2026 не работает (tcp timeout).
- Рабочий вход (с 08.12.2026): через Tailscale, `ssh -p 2222 root@100.75.85.13`, ключ `~/.ssh/id_ed25519`. Узел `vps-alarm`; `mib` (`100.104.189.111`) — второй сервер развёртывания, проект Daily Journal развёрнут в `/opt/daily_journal` 13.12 (чистая БД). Ход и проверки — в MIB_server `docs/journal-deploy-commands.md`.
- Каталог проекта: `/opt/daily_journal`.
- Compose: `docker compose -f docker-compose.prod.yml ...`; сервисы `web`, `celery`, `celery-beat`, `redis`.
- nginx: `server_name 194.58.223.7`; сертификат Let's Encrypt только на IP, отдельного домена у приложения нет.

## mib-server (вторая площадка)

- Проект в `/opt/daily_journal`; compose: `docker-compose.mib.yml`; nginx: `nginx-mib/nginx.conf`.
- БД: отдельный контейнер `postgres:16` (сервис `db`), `DB_HOST=db`, дамп 16-й версии с VPS ресторится напрямую; порт 5432 наружу не публикуется.
- Вход: `https://journal.mibdev.crazedns.ru` → CrazeDNS → `mib-server:2285` → `127.0.0.1:8080`; TLS снимает CrazeDNS, compose-nginx работает по HTTP.
- Деплой выполнен 13.12; ход и проверки — в MIB_server `docs/journal-deploy-commands.md`.
- Деплой версии с конвертом v4 (16.12.2026, ветка `feature/refactor-envelope`, коммит `57880e1`) — по отдельной инструкции `MIB_server/docs/daily-journal-v4-deploy.md`: полные команды, сборка образа на сервере, замена signing key, проверки и откат. CI не использовать — он деплоит на VPS.
- При изменении `.env` нужен `docker compose --env-file .env -f docker-compose.mib.yml up -d --force-recreate`, обычный `restart` не перечитывает env_file; `PUSH_CHANNEL_BASE_URL` должен быть отдельной строкой (иначе портится ключ подписи). После пересоздания `web` обязательно `docker compose ... restart nginx` — иначе compose-nginx использует старый IP и отдаёт `502`. VPS продолжает использовать `docker-compose.prod.yml` и не меняется.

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

## Push-уведомления через RuStore (QR-активация MobileGateway)

Сервер **не хранит push-токены**: для пользователя создаётся секретный топик
`dj_<hash>` и код активации. Приложение MobileGateway сканирует QR из профиля,
вызывает `POST /users/api/v1/push-channel/confirm/` и подписывается на топик
само. Контракт клиента — `docs/mobilegateway.md`, серверный план — `docs/fcm-plan.md`.

- Канал `rustore` публикует через **Topics API** `vkpns-topics.rustore.ru`: одна публикация на напоминание в топик пользователя. В `data` каждого пуша передаются `topic`, `sender`, `type`, `task_id`, `deadline`, `is_late`; TTL 1 час.
- Запросы идут через `requests`, для генерации QR на сервере добавлена зависимость `qrcode` (PNG).
- В консоли RuStore: **Инструменты → push-уведомления → Проекты**; оттуда берутся `RUSTORE_PROJECT_ID` (ID проекта) и `RUSTORE_SERVICE_TOKEN` (S2S-токен, до 5 токенов на проект). Токен не попадает в QR, логи и мобильное приложение.
- Переменные задаются в `/opt/daily_journal/.env` (или через CI/CD), в git не коммитятся:
  - `RUSTORE_PROJECT_ID=...`
  - `RUSTORE_SERVICE_TOKEN=...`
  - `RUSTORE_PUSH_TTL=3600s` — время жизни пуша в формате duration RuStore (`"1h"` не поддерживается); без поля RuStore хранит сообщение до 7 дней.
  - `PUSH_CHANNEL_BASE_URL` — HTTPS-хост для endpoint в QR. На VPS это `https://194.58.223.7` (`server_name` nginx и хост сертификата); домен `burm-server.com` в whitelist MobileGateway сейчас **не резолвится**. На mib-server адрес `https://journal.mibdev.crazedns.ru`; whitelist хостов в MobileGateway снят 13.12, добавлять его не нужно.
  - `PUSH_CHANNEL_SIGNING_KEY` — приватный Ed25519-ключ в base64 PEM для подписи конверта v4 и подписанного ответа. Секрет, только на сервере, в git не коммитится.
  - `PUSH_CHANNEL_KEY_ID=mg1` — прежний идентификатор ключа v3; в конверте v4 используется `cert.kid` из настроек.
   - `IDENTITY_ROOT_KEY`, `IDENTITY_ISSUER_KID`, `IDENTITY_ISSUER_PUB_KEY`, `IDENTITY_ISSUER_SIG` — вшитый root и подписанный intermediate Identity Service (`https://identity.mibdev.crazedns.ru`). Дефолты заданы в `settings.py`; `IDENTITY_ISSUER_SIG` нужен как fallback до первой загрузки кэша задачей `daily.tasks.refresh_identity_trust`.
   - `IDENTITY_KEYS_URL`, `IDENTITY_REVOCATIONS_URL` — адреса для фонового обновления intermediate и списка отзывов (кэш, проверка локальная).
- Миграции: `users/0009` (поля `push_topic`/`push_activation_code`/`push_confirmed_at`, удаление `RustoreDevice`, генерация каналов для существующих пользователей), `daily/0020` (удаление `PeriodicTask` реконсиляции), `users/0010` (модели `PushChannelRequest` и `IdentityNonce`), `users/0011` (обнуление каналов v3), `daily/0021` (PeriodicTask обновления доверия Identity Service). Расписание хранится в БД (`DatabaseScheduler`); проверить отсутствие старой задачи:
  ```bash
  docker compose -f docker-compose.prod.yml exec -T web python manage.py shell -c "from django_celery_beat.models import PeriodicTask; print(PeriodicTask.objects.filter(task='daily.tasks.sync_rustore_subscriptions').count())"
  ```
- **Конверт v4 (с 15.12.2026):** QR и ссылка несут подписанную заявку (`request_id`, TTL 170 с) и публичный `cert` провайдера (`kid=dj-sign-1`) с подписью офлайн root-ключом. В артефакте нет кода, топика и `sender`. Confirm по тому же пути `/users/api/v1/push-channel/confirm/` принимает `request_id` + proof с удостоверением устройства и возвращает подписанный ответ; удостоверение проверяется локально по root/intermediate, identity-сервис в момент проверки не вызывается. Старые каналы v3 обнулены миграцией `users/0011` — пользователи подключаются заново.
- В веб-профиле галочка «Push-уведомления в Rustore» редактируема. При включении браузер передаёт значение поля `trusted_device_id` в `POST /users/api/v1/push-channel/connect/`: сервер валидирует и сохраняет его, затем готовит канал и возвращает QR-код и ссылку для окна с отсчётом 170 → 0 секунд; браузер опрашивает `GET /users/api/v1/push-channel/status/` каждые 2,5 с. После `confirm` окно закрывается, галочка остаётся включённой; при истечении времени или закрытии окна без подтверждения галочка снимается и вызывается `disconnect/`. Повторное нажатие на включённую галочку тоже вызывает `disconnect/` (заявка инвалидируется, уходит `channel_disabled`).
- QR доступен по `GET /users/push-channel/qr/` (PNG для владельца, `Cache-Control: no-store`), ссылка — `GET /users/push-channel/link/?d=<base64url конверта>`. 180 секунд относятся только к ожиданию интерфейса: при отмене код очищается на сервере.
- Confirm-эндпоинт публичный, подлинность — подписанная заявка и удостоверение устройства, лимит 10 запросов/час на IP. После успешного confirm сервер выставляет `fcm_notifications=True` и `push_confirmed_at`, помечает `request_id` использованным (повтор — 409).
- **Доверенное устройство:** пользователь заполняет `trusted_device_id` в профиле (`dev_<32 hex>`, копируется из MobileGateway). Без него QR и заявка не создаются (`device_id_required`). При confirm проверяются `identity.device_id == proof.device_id` и `proof.device_id == trusted_device_id` (коды `identity_mismatch` и `device_not_allowed`, 403; заявка не сгорает). Смена `trusted_device_id` после выдачи QR ломает подтверждение — пользователь генерирует QR заново; ротация канала при смене поля не делается.
- Smoke-проверка перед проверкой бэкенда: консоль RuStore → проект → вкладка «Тестовые уведомления» → вставить push-токен устройства и отправить тестовый пуш.
- После деплоя: применить миграции, рестарт `web`/`celery`/`celery-beat`, отсканировать QR в MobileGateway и дождаться напоминания. Проверить в БД запись `NotificationAttempt(channel="rustore", status="sent")` и отсутствие новых пушей после снятия галочки. 429/5xx/сеть ретраятся Celery, 400/403 терминальные.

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
