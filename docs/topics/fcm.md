---
title: FCM
status: active
created: 2026-12-10
---

## Цель

Пуш-уведомления для мобильного приложения Daily Journal через RuStore Push (FCM-совместимый API) как третий канал наряду с Email и Telegram. Финальная схема — QR-активация секретного канала в отдельном приложении MobileGateway.

## Решено

- Провайдер — RuStore Push, REST через `requests`, без `firebase-admin`.
- Канал в БД — `NotificationAttempt.CHANNEL_RUSTORE`; TTL пуша 1 час; deep link не используется.
- Доставка — по топику на пользователя. Имя топика **секретное** (`dj_<random>`), а не `user-<id>`: при клиентской подписке угадываемое имя дало бы доступ к чужим напоминаниям.
- User выбирает способ «MobileGateway» галочкой `fcm_notifications`; сервер генерирует `push_topic` и код активации, показывает QR.
- QR содержит `endpoint` confirm-эндпоинта и код; топик возвращается в ответе confirm.
- Код многоразовый до ротации; QR генерируется на сервере.
- Снятие галочки: `fcm_notifications=False` + data-only `channel_disabled` в топик, клиент отписывается (best effort); при повторном включении — новый топик/код/QR.
- Отдельной кнопки «отозвать доступ» нет; её роль выполняет повторное включение с ротацией.
- QR несёт `payload.sender` (стабильное имя приложения, ключ канала); confirm и каждый push дублируют `sender`, приложение сверяет их. Топики уникальны префиксом по sender (`dj_`).
- Никакой регистрации push-токенов на сервере: `RustoreDevice`, token API, подписные задачи и реконсиляция удаляются.

## Сделано

- Реализована **финальная** схема QR-активации по `docs/fcm-plan.md`:
  - поля `push_topic`, `push_activation_code`, `push_confirmed_at` в `CustomUser` (`users/0009`);
  - `users/push_channel.py` — генерация, confirm, ротация, отключение, QR-конверт и PNG; общая логика галочки для веб-формы и `/me/`;
  - `POST /users/api/v1/push-channel/confirm/` (AllowAny, без JWT, 10 запросов/час на IP) и `GET /users/push-channel/qr/` (PNG, no-store);
  - публикация только в секретный топик, data-only `channel_disabled`, повторная проверка флага перед отправкой;
  - удалены `RustoreDevice`, token API, подписные/реконсиляционные задачи и env (`users/0009`, `daily/0020`).
- Документация обновлена: `docs/fcm-plan.md`, `docs/mobilegateway.md`, `docs/decisions.md`, `docs/deployment.md`, `docs/INDEX.md`.
- Проверки: `ruff check .`, `poetry run pytest -q` (101 passed), `makemigrations --check --dry-run`, `manage.py check`, `spectacular --validate` — зелёные.

## Блокировка

Нет.

## Следующий шаг

Деплой на VPS по `docs/deployment.md` и smoke-проверка интеграции по `docs/mobilegateway.md`: QR → confirm → подписка → пуш → `channel_disabled` → ротация при повторном включении.

## Файлы

- `docs/fcm-plan.md` (план), `docs/mobilegateway.md` (инструкция), `docs/decisions.md`, `docs/deployment.md`, `docs/INDEX.md`
- Код: `config/settings.py`, `config/test_settings.py`, `.env.sample`, `pyproject.toml`, `users/models.py`, `users/views.py`, `users/serializers.py`, `users/urls.py`, `users/admin.py`, `users/forms.py`, `users/tests.py`, `users/rustore_topics.py`, `users/push_channel.py`, `users/throttles.py`, `users/exceptions.py`, `users/migrations/0009`, `daily/services.py`, `daily/tasks.py`, `daily/tests.py`, `daily/migrations/0020`, `tests/factories.py`, `users/templates/users/partials/profile_form.html`

## Затронутые темы

- Почта на VPS (`closed/vps-smtp.md`) — изменены `config/settings.py`, `daily/tasks.py`, `docs/deployment.md`.

## Связи

- Почта на VPS (11.12): общие файлы `config/settings.py`, `daily/tasks.py`, `docs/deployment.md`; статус той темы не менялся.
