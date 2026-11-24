# Деплой и почта

## VPS

- Хост: `root@194.58.223.7 -p 2222`, ключ `~/.ssh/id_ed25519`. Алиас `mib` (`100.104.189.111`) — другой сервер, проекта там нет.
- Каталог проекта: `/opt/daily_journal`.
- Compose: `docker compose -f docker-compose.prod.yml ...`; сервисы `web`, `celery`, `celery-beat`, `redis`.
- nginx: `server_name 194.58.223.7`; сертификат Let's Encrypt только на IP, отдельного домена у приложения нет.

## Почта

- `EMAIL_BACKEND = django.core.mail.backends.smtp.EmailBackend`.
- `EMAIL_HOST = smtp.yandex.ru`, `EMAIL_PORT = 465`, `EMAIL_USE_SSL = True`, `EMAIL_TIMEOUT = 15`.
- Отправитель `mib.dev@yandex.ru`; пароль приложения задан в `/opt/daily_journal/.env`.
- `django-anymail` в образе не установлен, переменные Brevo кодом не используются.
- Задеплоенный образ: `ghcr.io/burmspb-code/daily_journal:latest`, image ID `ba779bea2428`.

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

```bash
nc -vz -w 5 smtp.yandex.ru 465
cd /opt/daily_journal
docker compose -f docker-compose.prod.yml exec -T web python -c "
import os; os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings')
from django.core.mail import send_mail
print(send_mail('SMTP test', 'test', 'mib.dev@yandex.ru', ['burmspb@gmail.com'], fail_silently=False))
"
```

`send_mail` должен вернуть `1`. Затем повторить регистрацию и повторную отправку ссылки активации.

## Побочное, не связанное с почтой

В логах `web` встречается `Invalid HTTP_HOST header: 'cloudflare.com'` / `DisallowedHost` — не влияет на отправку почты.
