---
title: Подключение Push-уведомлений
status: active
created: 2026-12-15
---

## Цель
Подключить push-уведомления в Daily Journal для мобильных пользователей.

## Решено
- Переход на конверт v4 (`MIB_server/docs/push-channel-envelope-v4.md`): QR/ссылка несут подписанную заявку без секрета — `request_id`, `expires_at` (TTL 170 с), `cert` + `cert_sig`, `sig`; `code`, `sender`, `push_topic`, `wait_*` из артефакта убираются.
- Границы: только Daily Journal. MobileGateway и identity-сервис не меняются (сервис уже развёрнут и проверен).
- Ключ провайдера: приватный Ed25519 из `C:\secure\daily-journal-sign-1.key` (32 байта, только у владельца, в git не попадает), записан в локальный `.env` как `PUSH_CHANNEL_SIGNING_KEY` в base64 PEM. Публичная часть и `cert_sig` — из `C:\My_projects\MIB_server\docs\daily-journal-push-cert.json`: `provider=daily_journal`, `kid=dj-sign-1`, `pub_key=VrDBUleMZR2Z0nInVAIKQ6ZdC85Yi5nPqMJNFWrK4Cg`, `expires_at=2027-12-15T00:00:00Z`. Подпись cert проверена вшитым root-ключом (`xcQe-…`), приватный ключ соответствует pub_key.
- Endpoint: путь остаётся `/users/api/v1/push-channel/confirm/`, меняется только протокол (вместо `{"code": ...}` — `request_id` + удостоверение + proof, подписанный ответ). Хост — из `PUSH_CHANNEL_BASE_URL`, например `https://journal.mibdev.crazedns.ru/users/api/v1/push-channel/confirm/` (укороченный путь в примере v4-доки — ошибка, пользователь исправляет документацию).
- Все каналы v3 обнуляются/ротируются: старые коды не работают, пользователи подключаются заново по v4.
- Привязка: `request_id → аккаунт` в БД, заявку выдаёт только авторизованный пользователь; удостоверение устройства проверяется на подлинность без сверки `device_id` (в нём нет `account_id`).
- Smoke: реальный enrollment-код не нужен — проверка юнит-тестами с подписанными фикстурами.
- Identity-сервис: `https://identity.mibdev.crazedns.ru`, root и intermediate `iss-1` (`y4vI2V9…`) опубликованы, проверка удостоверений локальная, без обращения к сервису.

## Сделано
- Новая тема создана 15.12.2026.
- Изучена текущая схема подключения push: сервер не хранит токены, выдаёт секретный `push_topic` (`dj_<hash>`) и многоразовый код; MobileGateway сканирует подписанный Ed25519 QR/ссылку, вызывает `confirm/` и подписывается через RuStore SDK сам.
- Изучены API `confirm/`, `connect/`, `status/`, `disconnect/`, генерация QR (`users/push_channel.py`), публикация напоминаний и `channel_disabled` через Topics API (`daily/tasks.py`, `users/rustore_topics.py`), UI-логика окна на 180 секунд с опросом каждые 2,5 с (`profile.js`).
- Изучена спецификация v4 (`MIB_server/docs/push-channel-envelope-v4.md`), инструкция Identity Service и руководство для потребителей, а также серверная документация `identity-service.txt`: сервис развёрнут на `https://identity.mibdev.crazedns.ru`, root и intermediate (`iss-1`) опубликованы и проверены, E2E-потоки enroll/renew/pair/revoke проходят; сервис не знает форматы конвертов приложений.
- 15.12.2026 подготовлен боевой `cert`/`cert_sig` провайдера `daily_journal`, `kid=dj-sign-1`: публичная часть — `MIB_server/docs/daily-journal-push-cert.json`, приватный ключ провайдера записан в локальный `.env` в base64 PEM. Тестовый конверт v4 с этим сертификатом проходит проверку реального парсера MobileGateway.
- **Реализовано:** конверт v4 и протокол подтверждения в Daily Journal. Новые модели `PushChannelRequest`/`IdentityNonce`, локальная проверка identity (`users/identity.py`), подпись конверта и ответа, `confirm/` с proof и 409 на повтор, PeriodicTask обновления доверия, миграции `users/0010`/`0011` и `daily/0021`, push без `sender` в `data`. Документация (`fcm-plan.md`, `mobilegateway.md`, `deployment.md`, `.env.sample`) обновлена. Проверки: `ruff check .` чисто, `poetry run pytest -q` — 109 passed.
- **16.12 доверенное устройство:** поле `CustomUser.trusted_device_id` (`dev_<32 hex>`, миграция `users/0012`), валидация `users/device_id.py`, проверки `identity.device_id == proof.device_id` и `proof.device_id == trusted_device_id` в `confirm_channel()` до пометки заявки, коды ошибок `{"error": ..., "detail": ...}`. QR не выдаётся без device_id. Тесты дополнены — 114 passed.
- **17.12 подпись proof:** `request_id` включён в подпись proof; переходного режима нет — подпись без `request_id` и proof с подменённым `request_id` отклоняются. Тесты: 117 passed.
- **31.12 синхронизация агентских файлов:** универсальные файлы обновлены из `_agent-kit\Старт нового проекта`, локальный режим одной модели сохранён; код темы не менялся.
- **31.12 `channel_id` и TTL в push:** по обновлённой инструкции MobileGateway (`rustore-notification-channel-requirements.md`) `channel_id: "mg_notifications"` перенесён в `message.android.notification.channel_id` (в `message.notification` API игнорирует это поле), TTL переведён в duration `"3600s"` (`"1h"` неверный формат); `channel_disabled` остался data-only с `android.ttl`. Проверки: `ruff check .` чисто, `poetry run pytest -q` — 119 passed.
- **31.12 исправление после боевого деплоя:** реальный Topics API отклонил payload (`HTTP 400: message.android.notification: title is a required field, ... body is a required field`), из-за чего попытки №41–42 стали `failed` и пуши перестали приходить даже в шторку. В `android.notification` добавлены `title` и `body` (те же, что в `message.notification`); инструкция в `docs/mobilegateway.md` и `docs/fcm-plan.md` уточнена. Проверки: `ruff check .` чисто, `pytest` — 119 passed; публикация в боевой топик снова даёт `sent`.
- **31.12 дизайн всплывающих окон:** окна сообщений (`#notificationModal`, `#limitErrorModal`, `#pastTimeWarningModal`) сужены до 420px против 500px у модальных окон профиля/задачи; обновлён cache-buster `tasks.css`.
- **31.12 сохранение `device_id` при включении галочки:** `profile.js` передаёт введённое значение в `POST /users/api/v1/push-channel/connect/`; сервер валидирует и сохраняет его до `start_connection()`, при ошибке возвращает 400 без создания заявки. Проверки: `ruff check .` чисто, `poetry run pytest -q` — 119 passed.

## Блокировка
Нет. Все вводные получены: приватный ключ записан в локальный `.env`, endpoints и протокол согласованы, границы — только Daily Journal.

## Следующий шаг
Обновить MobileGateway на подпись proof с `request_id` и деплой сервера синхронно (переходного режима нет). Перед деплоем заменить `RUSTORE_PUSH_TTL=1h` на `3600s` в `.env` на серверах (иначе старое значение перекроет дефолт). Smoke по `docs/mobilegateway.md`: пользователь вводит `device_id` из MobileGateway → QR → confirm доверенным устройством с подписью, включающей `request_id`; чужое устройство получает `device_not_allowed` и не сжигает QR; свежий reminder даёт heads-up-баннер и `notification_channel_diagnostics` (`mg=4`).

## Файлы
- `docs/fcm-plan.md`, `docs/mobilegateway.md`, `docs/deployment.md`, `docs/decisions.md`
- Код: `users/push_channel.py`, `users/identity.py`, `users/device_id.py`, `users/exceptions.py`, `users/views.py`, `users/serializers.py`, `users/forms.py`, `users/urls.py`, `users/models.py`, `users/rustore_topics.py`, `users/throttles.py`, `config/settings.py`, `daily/services.py`, `daily/tasks.py`, `static/daily/js/profile.js`, `users/templates/users/partials/push_connect_artifacts.html`

## Затронутые темы
- FCM (`closed/fcm.md`) — реализованный push-канал через RuStore и MobileGateway; новая тема продолжает это направление.

## Связи
- FCM (15.12): создана новая тема по подключению push-уведомлений на базе реализованной QR-активации; статус той темы не менялся.
- Агентный workflow и темы (31.12): обновлены `AGENTS.md`, `docs/workflow.md`, `КОМАНДЫ.md`, `ИНСТРУКЦИЯ.md` и команды `/o/*` из `_agent-kit\Старт нового проекта`; статус той темы не менялся.
- FCM (31.12): обновлены общие файлы `daily/tasks.py`, `daily/tests.py`, `docs/fcm-plan.md`, `docs/mobilegateway.md` (`channel_id: "mg_notifications"`); статус той темы не менялся.
- Почта на VPS (31.12): обновлён общий файл `daily/tasks.py` (`channel_id` в push-напоминании); статус той темы не менялся.
- FCM (31.12): обновлены общие файлы `users/views.py`, `users/tests.py`, `docs/deployment.md`, `static/daily/js/profile.js` (сохранение введённого `device_id` перед connect); статус той темы не менялся.
- Почта на VPS (31.12): обновлён общий файл `docs/deployment.md`; статус той темы не менялся.
- Диагностика (31.12): обновлён общий файл `docs/deployment.md`; статус той темы не менялся.
