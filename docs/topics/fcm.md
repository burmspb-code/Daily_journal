---
title: FCM
status: active
created: 2026-12-10
---

## Цель

Пуш-уведомления для мобильного приложения Daily Journal. Реализовано через RuStore Push (FCM-совместимый API) как третий канал наряду с Email и Telegram.

## Решено

- Отправка через RuStore API `POST https://vkpns.rustore.ru/v1/projects/{project_id}/messages:send`, авторизация `Bearer {ss_token}`, без `firebase-admin`.
- `project_id` и сервисный токен передаются через env (`RUSTORE_PROJECT_ID`, `RUSTORE_SERVICE_TOKEN`), в репозиторий не попадают.
- TTL пуша — 1 час (`RUSTORE_PUSH_TTL`): по умолчанию RuStore хранит недоставленное сообщение 4 недели.
- Deep link не используется: приложение открывает главный экран и добавляет уведомление в список; в `data` передаются строки `task_id`, `type`, `deadline`, `is_late`.
- Хранение токенов — модель `RustoreDevice` (несколько устройств, деактивация при 400/404); флаг `fcm_notifications` по умолчанию `False`.

## Сделано

- Добавлены `RUSTORE_*` настройки и шаблон `.env.sample`.
- Созданы модели `RustoreDevice` и `CustomUser.fcm_notifications`, миграции `users/0007` и `daily/0018`.
- Добавлены API `POST/DELETE /users/api/v1/fcm-token/` и флаг в `/api/v1/me/`, профиль и админка.
- Добавлены канал `NotificationAttempt.CHANNEL_RUSTORE` и Celery-задача `send_rustore_notification` с ретраями и деактивацией устаревших токенов.
- Конвейер `ReminderNotificationService` ставит RuStore-пуши в очередь при включённом флаге и наличии активных токенов.
- Написаны тесты API и конвейера; `ruff check .` и `poetry run pytest -q` — зелёные (91 passed).

## Блокировка

Нет.

## Следующий шаг

После деплоя сделать smoke-отправку из консоли RuStore и проверить запись `channel="rustore", status="sent"`; затем закрыть тему по `/o/finish`.

## Файлы

- `.env.sample`
- `config/settings.py`, `config/test_settings.py`
- `daily/models.py`, `daily/migrations/0018_alter_notificationattempt_channel.py`
- `daily/services.py`, `daily/tasks.py`, `daily/tests.py`
- `users/models.py`, `users/migrations/0007_customuser_fcm_notifications_rustoredevice.py`
- `users/admin.py`, `users/forms.py`, `users/serializers.py`, `users/urls.py`, `users/views.py`, `users/tests.py`
- `tests/factories.py`
- `docs/decisions.md`, `docs/deployment.md`, `docs/topics/fcm.md`

## Затронутые темы

- Почта на VPS (`closed/vps-smtp.md`) — изменены `config/settings.py` и `daily/tasks.py`.

## Связи

- Почта на VPS (11.12): общие файлы `config/settings.py` и `daily/tasks.py`; статус той темы не менялся.
