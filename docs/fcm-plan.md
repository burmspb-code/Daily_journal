# План перехода на QR-активацию канала RuStore (MobileGateway)

Статус: **план**, реализация выполняется в отдельной сессии.

## 1. Итоговая архитектура

Daily Journal не взаимодействует с мобильным приложением для регистрации push-токенов. Вместо этого:

1. Пользователь в профиле Daily Journal ставит галочку «Уведомления через MobileGateway (RuStore)».
2. Сервер генерирует для него **секретный канал**: `push_topic` и `push_activation_code`, сохраняет их и показывает QR-код.
3. Пользователь сканирует QR в отдельном приложении **MobileGateway**. QR содержит адрес confirm-эндпоинта и код активации; топик в QR не кладётся.
4. MobileGateway вызывает `POST /users/api/v1/push-channel/confirm/` с кодом, получает в ответе `push_topic` и подписывается через `RuStorePushClient.subscribeToTopic(push_topic)`.
5. Сервер при ожидаемом напоминании публикует **только в топик этого пользователя**.
6. Снятие галочки: `fcm_notifications=False` + data-only сообщение `channel_disabled` в текущий топик; MobileGateway по нему отписывается (best effort).
7. Повторная установка галочки: сервер **ротирует** `push_topic` и код, показывает новый QR; пользователь сканирует его заново.
8. Старый QR и старый топик после ротации бесполезны: сервер туда не пишет.

Решения, зафиксированные с пользователем:

- QR содержит endpoint подтверждения и код; топик возвращается в ответе confirm.
- Код активации многоразовый до ротации (несколько устройств можно подписать одним QR).
- QR генерируется на сервере.
- При снятии галочки — «полная отписка»: flag false + `channel_disabled` + отписка на клиенте; при повторном включении — новый QR и новая подписка.
- Отдельной кнопки «отозвать доступ» нет: её роль выполняет повторное включение с ротацией.
- Идентификатор канала передаётся в `data["topic"]` всех сообщений, включая служебные: Flutter-плагин не передаёт `RemoteMessage.from`, поэтому контракт не зависит от нативного поля.
- Deep link не используется; тап по пушу открывает список уведомлений внутри MobileGateway.

## 2. Текущее состояние, которое нужно заменить

Сейчас в репозитории реализована **промежуточная схема** с регистрацией push-токенов:

- `RustoreDevice` и поля подписки в `users/models.py`;
- `POST/DELETE /users/api/v1/fcm-token/`;
-Celery-задачи `subscribe_rustore_topic`, `unsubscribe_rustore_token`, `sync_rustore_subscriptions`, `send_rustore_notification_to_tokens`;
- `users/rustore_topics.py` с server-side `batch_subscribe`/`batch_unsubscribe`;
- data-миграция `daily/0019` с PeriodicTask реконсиляции;
- env `RUSTORE_DELIVERY_MODE`, `RUSTORE_RECONCILE_ENABLED`.

Вся эта часть подлежит удалению или переделке. `NotificationAttempt`, канал `rustore`, `RUSTORE_PUSH_TTL` и общая логика дедупликации остаются.

## 3. Изменения в модели данных

`CustomUser` — новые поля:

- `push_topic` — `CharField(max_length=64, unique=True, null=True, blank=True)`, генерируется как `dj-<secrets.token_urlsafe(16)>`;
- `push_activation_code` — `CharField(max_length=64, unique=True, null=True, blank=True)`, генерируется как `djact_<secrets.token_urlsafe(24)>`;
- `push_confirmed_at` — `DateTimeField(null=True, blank=True)`.

Существующее поле `fcm_notifications` (default `False`) остаётся как главный гейт публикации.

Удаляются:

- модель `RustoreDevice` и её миграции (добавляется новая миграция на `DeleteModel`);
- поля `is_subscribed`, `subscription_error`, `synced_at` — вместе с моделью;
- PeriodicTask «RuStore Push — реконсиляция подписок» — data-миграцией удаления;
- env `RUSTORE_DELIVERY_MODE`, `RUSTORE_RECONCILE_ENABLED` — из settings, `.env`, `.env.sample`, `test_settings`.

Data-миграция для существующих пользователей: если у пользователя уже есть `fcm_notifications=True`, но нет `push_topic` — сгенерировать ему topic и код (QR можно будет показать в профиле).

## 4. Отдельный слой QR-активации

Новый модуль `users/push_channel.py` с функциями:

- `generate_channel(user)` — создаёт/возвращает `push_topic` и `push_activation_code`, сохраняет; идемпотентен, если канал уже есть;
- `confirm_channel(code)` — ищет пользователя по коду, выставляет `push_confirmed_at=timezone.now()`, возвращает `user.push_topic`; код не одноразовый;
- `rotate_channel(user)` — генерирует новые `push_topic`/`push_activation_code`, сбрасывает `push_confirmed_at`;
- `disable_channel(user)` — ставит `fcm_notifications=False` и ставит в очередь control-сообщение `channel_disabled`;
- `qr_payload(user)` — возвращает универсальный конверт:
  ```json
  {
    "v": 1,
    "action": "push_channel_confirm",
    "endpoint": "<abs URL confirm>",
    "payload": {"code": "<code>", "expires_at": null}
  }
  ```
  Поле `payload` специфично для `action`; формат конверта одинаков для всех будущих QR.
- `qr_png(payload)` — каноническая сериализация (`json.dumps(..., sort_keys=True, separators=(",", ":"), ensure_ascii=False)`) и генерация PNG через `qrcode` с `ERROR_CORRECT_M`.

Конверт спроектирован так, чтобы MobileGateway парсил **все** QR одинаково: проверяет `v`, `action`, `endpoint` и передаёт `payload` нужному обработчику. Сейчас зарегистрировано одно действие `push_channel_confirm`; новые действия добавляются без изменения парсера.

Безопасность:

- логировать только хвост кода/топика (последние 6 символов);
- confirm-эндпоинт ограничен throttling (например, 10 запросов/час на IP);
- сравнение кода идёт через уникальный индекс БД;
- QR не содержит сам топик.

## 5. API и веб

### Confirm endpoint

`POST /users/api/v1/push-channel/confirm/`:

- `permission_classes = (AllowAny,)`, `authentication_classes = []` — JWT не требуется, секрет — код;
- сериализатор `PushChannelConfirmSerializer(code)`;
- запрос: `{"code": "djact_..."}`;
- ответ 200: `{"detail": "Канал подтверждён.", "push_topic": "dj-..."}`;
- ошибки: 400 — невалидный код, 429 — лимит.

### Профиль

- Чекбокс `fcm_notifications` уже есть в веб-профиле, `/api/v1/me/` и админке.
- При переходе `False → True`:
  - если `push_topic` нет — `generate_channel(user)`;
  - показать QR и подсказку «отсканируйте в MobileGateway»;
  - если канал уже подтверждён — оставить как есть.
- При переходе `True → False`: `disable_channel(user)`.
- При повторном `False → True` после отключения: `rotate_channel(user)` и показать новый QR.

QR отдаётся отдельным web view (например, `GET /users/push-channel/qr/`), который возвращает PNG (`Content-Type: image/png`) для авторизованного пользователя. Генерация — библиотекой `qrcode` (Pillow уже в зависимостях); добавить `qrcode` в `pyproject.toml`.

Логика включения/выключения должна быть общей для веб-формы и `/api/v1/me/` — вынести в `users/push_channel.py` и вызывать из `UserSerializer.update` и из `UserProfileUpdateView.form_valid`, чтобы не было двух расходящихся путей.

## 6. Celery-задачи

Оставляем/переделываем:

- `send_rustore_notification(attempt_id, push_topic, task_name, deadline, is_late, task_id)` — публикация через `users.rustore_topics.publish` с `notification`/`data`/`android.ttl`. В `data` обязательно добавляется `"topic": push_topic`: Flutter-плагин `flutter_rustore_push` не пробрасывает нативное поле `RemoteMessage.from`, поэтому маршрутизация канала на клиенте идёт только через `data["topic"]`. **Перед публикацией перепроверять `attempt.task.owner.fcm_notifications`**: если флаг выключен, записать `failed` с текстом «Канал RuStore отключён пользователем» и не отправлять. Ретраи — только 429/5xx/сеть; 400/403 терминальные.
- `send_push_channel_control(user_id, control_type)` — data-only publish в `user.push_topic` без секции `notification`. В `data` обязательно передаётся `"topic": user.push_topic`, иначе приложение не сможет понять, какой канал отключать. Тип `channel_disabled`; attempted не создаётся. Запускается из `disable_channel`.

Удаляем: `subscribe_rustore_topic`, `unsubscribe_rustore_token`, `sync_rustore_subscriptions`, `send_rustore_notification_to_tokens`.

`users/rustore_topics.py` оставляем только с `publish()` (и базовыми хелперами); `subscribe()`/`unsubscribe()` серверу больше не нужны.

## 7. Оркестратор

`ReminderNotificationService._process_new_reminders()`:

- блок RuStore: `if task.owner.fcm_notifications and task.owner.push_topic:` → `_enqueue_notification(..., celery_task=send_rustore_notification, delivery_kwargs={"push_topic": ..., ...})`;
- никаких запросов к `RustoreDevice` и токенам;
- дедупликация через `NotificationAttempt(task, channel, scheduled_for)` сохраняется;
- при выключенном флаге attempt не создаётся.

## 8. Тесты

- `users/tests.py`: генерация канала, confirm валидным/невалидным кодом, повторный confirm тем же кодом, throttle, relay Topic в ответе; включение/выключение галочки через `/me/` и веб-профиль; ротация при повторном включении; удаление `channel_disabled` control-задачи.
- `daily/tests.py`: публикация в `push_topic`, payload (`title`, `body`, `data`, `ttl=1h`), флаговая проверка перед отправкой, data-only control-сообщение, ретраи 429/5xx, терминальные 400/403, отсутствие attempt при выключенном флаге.
- `users/rustore_topics.py`: тест URL/заголовков/разбора ответа.
- Миграции: data-миграция генерации каналов для существующих пользователей.
- Проверки: `ruff check .`, `poetry run pytest -q`, `makemigrations --check --dry-run`, `manage.py check`, `spectacular --validate`, AST-аудит docstrings новых функций/классов.

## 9. Документация

- `docs/fcm-plan.md` — этот план.
- `docs/mobilegateway.md` — подробная инструкция для разработчика MobileGateway (переписать под QR-схему).
- `docs/decisions.md` — зафиксировать отказ от token API в пользу QR-активации.
- `docs/topics/fcm.md` — обновить статус/следующий шаг/файлы.
- `docs/deployment.md` — обновить раздел RuStore после реализации.
- `docs/INDEX.md` — добавить план в карту документации.

## 10. Деплой и smoke после реализации

1. Обновить `pyproject.toml`/lock, образ, переменные окружения.
2. Применить миграции (создание `push_topic`, удаление `RustoreDevice`, удаление PeriodicTask).
3. Пересоздать `web`/`celery`/`celery-beat`.
4. В профиле включить галочку → появился QR → отсканировать в MobileGateway → confirm → подписка.
5. Создать задачу с напоминанием на 1–2 минуты вперёд → пуш пришёл → в БД `NotificationAttempt(channel="rustore", status="sent")`.
6. Снять галочку → control `channel_disabled`, новых пушей нет.
7. Поставить галочку снова → новый QR → старый канал молчит.

## 11. Вне scopes

- Deep link по пушу не делается.
- Replay пропущенных напоминаний при повторном включении не делается.
- Отдельная кнопка «отозвать доступ» не делается.
