# Карта проекта Daily Journal

## Правила проекта

- Тесты: `poetry run pytest -q` (на 12.12.2026 — 97 passed).
- Линтер: `ruff check .` перед коммитом.
- Ветка `develop` — источник истины; рабочие ветки от неё. Текущая рабочая: `feature/yandex-smtp`.
- Отправка почты только через Django `EMAIL_BACKEND` / Яндекс SMTP (`smtp.yandex.ru:465`, SSL). Brevo, `django-anymail` и Cloud Function удалены осознанно.
- Статус напоминания сбрасывается в «Создана» только при изменении или удалении `reminder_at`. Правка названия, комментария и периодичности статус не трогает.
- Ответы пользователю — на русском языке.
- Две площадки развёртывания: VPS `root@194.58.223.7 -p 2222`, проект в `/opt/daily_journal`, compose `docker-compose.prod.yml` (сейчас рабочая); `mib-server` (`ssh mib`), проект в `/opt/daily_journal`, compose `docker-compose.mib.yml` и `nginx-mib/nginx.conf` (деплой выполнен 13.12, база чистая). Публичный адрес на mib-server — `https://journal.mibdev.crazedns.ru` (CrazeDNS → `:2285` → `127.0.0.1:8080`).
- Python 3.14 и `requires-python = ">=3.14,<3.15"` — корректны, менять не нужно.
- QR push-канала: endpoint только HTTPS с хоста из whitelist MobileGateway. Сейчас рабочий хост — `194.58.223.7` (`server_name` nginx и сертификат); `burm-server.com` в whitelist есть, но не резолвится. На mib-server используется хост `journal.mibdev.crazedns.ru` (`PUSH_CHANNEL_BASE_URL` задан в `.env`). Whitelist хостов в MobileGateway снят 13.12 — добавлять новый хост больше не нужно; подлинность конверта проверяется подписью Ed25519 (`kid=mg1`).
- Не предлагать автоматическую очистку данных пользователя; решение по лимитам задач и закладок остаётся за ним.

## Карта документации

| Файл | Когда читать |
|---|---|
| `КОМАНДЫ.md` | шпаргалка команд `/o/*` для пользователя |
| `ИНСТРУКЦИЯ.md` | как устроен набор и как его обновлять |
| `docs/workflow.md` | сценарии команд `/o/*` |
| `docs/agent-settings.md` | манифест команд, моделей и правил |
| `docs/topics/INDEX.md` | выбор и переключение тем |
| `docs/deployment.md` | VPS, SMTP, БД, RuStore Push, тикет AdminVPS |
| `docs/fcm-plan.md` | подробный план перехода на QR-активацию канала MobileGateway |
| `docs/trusted-device-instruction.md` | требование по привязке push-канала к доверенному устройству |
| `docs/v4-proof-signature-fix.md` | исправление подписи proof v4 (request_id в подписи, переходный режим) |
| `docs/mobilegateway.md` | контракт и инструкция для разработчика отдельного приложения MobileGateway |
| `docs/trusted-device-instruction.md` | требование: привязка push-канала к доверенному device_id пользователя |
| `docs/decisions.md` | почему приняты те или иные решения |
| `docs/handoff.md` | быстрая сводка активной темы |
| `opencode.json` | модели, агенты, компактизация |
