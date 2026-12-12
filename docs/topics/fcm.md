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

- Реализована **промежуточная** схема с серверной подпиской токенов: `RustoreDevice`, `users/rustore_topics.py`, `POST/DELETE /users/api/v1/fcm-token/`, Celery-задачи подписки/реконсиляции, канал `rustore`, tasks `send_rustore_notification*`.
- Подготовлены документы для перехода к финальной схеме:
  - `docs/fcm-plan.md` — подробный план реализации QR-активации;
  - `docs/mobilegateway.md` — подробная инструкция для разработчика отдельного приложения MobileGateway;
  - `docs/decisions.md`, `docs/deployment.md`, `docs/INDEX.md` — обновлены.
- Проверки промежуточного кода: `ruff check .`, 97 тестов, `makemigrations --check`, `manage.py check`, `spectacular --validate` — зелёные.

## Блокировка

Нет.

## Следующий шаг

В новой сессии реализовать `docs/fcm-plan.md`: добавить `push_topic`/код/подтверждение, QR и confirm-эндпоинт, удалить token-слой, переписать задачу отправки и тесты; затем деплой и smoke-проверка по `docs/mobilegateway.md`.

## Файлы

- `docs/fcm-plan.md` (план), `docs/mobilegateway.md` (инструкция), `docs/decisions.md`, `docs/deployment.md`, `docs/INDEX.md`
- Промежуточный код: `config/settings.py`, `config/test_settings.py`, `.env.sample`, `users/models.py`, `users/views.py`, `users/tests.py`, `users/rustore_topics.py`, `users/migrations/0007`, `users/migrations/0008`, `daily/models.py`, `daily/services.py`, `daily/tasks.py`, `daily/tests.py`, `daily/migrations/0018`, `daily/migrations/0019`, `tests/factories.py`

## Затронутые темы

- Почта на VPS (`closed/vps-smtp.md`) — изменены `config/settings.py`, `daily/tasks.py`, `docs/deployment.md`.

## Связи

- Почта на VPS (11.12): общие файлы `config/settings.py`, `daily/tasks.py`, `docs/deployment.md`; статус той темы не менялся.
