# План перехода на QR-активацию канала RuStore (MobileGateway)

Статус: **реализовано 12.12.2026** (серверная часть). Ниже — исходный план; фактические отличия перечислены в конце документа. Следующий шаг — деплой и smoke-проверка по `docs/mobilegateway.md`.

## 1. Итоговая архитектура

Daily Journal не взаимодействует с мобильным приложением для регистрации push-токенов. Вместо этого:

1. Пользователь в профиле Daily Journal ставит галочку «Уведомления через MobileGateway (RuStore)».
2. Сервер генерирует для него **секретный канал**: `push_topic` и `push_activation_code`, сохраняет их и показывает QR-код.
3. Пользователь сканирует QR в отдельном приложении **MobileGateway**. QR содержит адрес confirm-эндпоинта, код активации и `sender` — человекочитаемое имя серверного приложения; топик в QR не кладётся.
4. MobileGateway вызывает `POST /users/api/v1/push-channel/confirm/` с кодом, получает в ответе `push_topic` и `sender`, сверяет `sender` со значением из QR и подписывается через `RuStorePushClient.subscribeToTopic(push_topic)`.
5. Сервер при ожидаемом напоминании публикует **только в топик этого пользователя**; в `data` передаются `topic` и `sender`.
6. Снятие галочки: `fcm_notifications=False` + data-only сообщение `channel_disabled` с `topic` и `sender`; MobileGateway полностью удаляет канал и его историю.
7. Повторная установка галочки: сервер **ротирует** `push_topic` и код, показывает новый QR; пользователь сканирует его заново.
8. Старый QR и старый топик после ротации бесполезны: сервер туда не пишет.

Решения, зафиксированные с пользователем:

- QR содержит endpoint подтверждения и код; топик возвращается в ответе confirm.
- Код активации многоразовый до ротации (несколько устройств можно подписать одним QR).
- QR генерируется на сервере.
- При снятии галочки — «полная отписка»: flag false + `channel_disabled` + отписка на клиенте; при повторном включении — новый QR и новая подписка.
- Отдельной кнопки «отозвать доступ» нет: её роль выполняет повторное включение с ротацией.
- Идентификатор канала передаётся в `data["topic"]` всех сообщений, включая служебные: Flutter-плагин не передаёт `RemoteMessage.from`, поэтому контракт не зависит от нативного поля.
- `payload.sender` обязателен в QR и дублируется в ответе confirm и в `data` каждого пуша. Это ключ канала в MobileGateway; имя стабильное, уникально между серверными приложениями.
- Имя топика уникально между отправителями за счёт префикса по sender (`dj_<hash>` для Daily Journal).
- Все серверные приложения работают в одном RuStore-проекте MobileGateway, но у каждого свой S2S-токен; токены не попадают в QR, логи и мобильное приложение.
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

- `push_topic` — `CharField(max_length=64, unique=True, null=True, blank=True)`, генерируется как `dj_<secrets.token_hex(16)>`; префикс `dj_` соответствует sender `Daily Journal` и гарантирует уникальность между отправителями;
- `push_activation_code` — `CharField(max_length=64, unique=True, null=True, blank=True)`, генерируется как `djact_<secrets.token_urlsafe(24)>`;
- `push_confirmed_at` — `DateTimeField(null=True, blank=True)`.

Константа `SENDER_NAME = "Daily Journal"` (непустая строка до 30 символов) задаётся в коде, а не в env: смена sender для выданных каналов заставит MobileGateway создать новый канал. При необходимости смены sender — отдельная миграция и повторное сканирование QR.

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
- `confirm_channel(code)` — ищет пользователя по коду, выставляет `push_confirmed_at=timezone.now()`, возвращает `user.push_topic` и `SENDER_NAME`; код не одноразовый;
- `rotate_channel(user)` — генерирует новые `push_topic`/`push_activation_code`, сбрасывает `push_confirmed_at`;
- `disable_channel(user)` — ставит `fcm_notifications=False` и ставит в очередь control-сообщение `channel_disabled`;
- `qr_payload(user)` — возвращает универсальный конверт:
  ```json
  {
    "v": 1,
    "action": "push_channel_confirm",
    "endpoint": "<abs URL confirm>",
    "payload": {
      "code": "<code>",
      "expires_at": null,
      "sender": "Daily Journal"
    }
  }
  ```
  Поле `payload` специфично для `action`; формат конверта одинаков для всех будущих QR.
- `qr_png(payload)` — каноническая сериализация (`json.dumps(..., sort_keys=True, separators=(",", ":"), ensure_ascii=False)`) и генерация PNG через `qrcode` с `ERROR_CORRECT_M`.

Конверт спроектирован так, чтобы MobileGateway парсил **все** QR одинаково: проверяет `v`, `action`, `endpoint` и передаёт `payload` нужному обработчику. Сейчас зарегистрировано одно действие `push_channel_confirm`; новые действия добавляются без изменения парсера.

Безопасность:

- логировать только хвост кода/топика (последние 6 символов);
- confirm-эндпоинт ограничен throttling (например, 10 запросов/час на IP);
- сравнение кода идёт через уникальный индекс БД;
- QR не содержит сам топик;
- `sender` проверяется на непустоту и длину ≤ 30, стабилен для приложения и уникален между серверными приложениями;
- endpoint в QR — только HTTPS и только с хоста из whitelist MobileGateway (`194.58.223.7`, `burm-server.com`). Новый хост другого приложения сначала добавляется в whitelist;
- S2S-токен хранится только в env серверного приложения и не попадает в QR, логи или мобильное приложение.

## 5. API и веб

### Confirm endpoint

`POST /users/api/v1/push-channel/confirm/`:

- `permission_classes = (AllowAny,)`, `authentication_classes = []` — JWT не требуется, секрет — код;
- сериализатор `PushChannelConfirmSerializer(code)`;
- запрос: `{"code": "djact_..."}`;
- ответ 200: `{"detail": "Канал подтверждён.", "push_topic": "dj_...", "sender": "Daily Journal"}`;
- MobileGateway сверяет `sender` из ответа с `payload.sender` из QR; при расхождении канал не создаётся;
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

- `send_rustore_notification(attempt_id, push_topic, task_name, deadline, is_late, task_id)` — публикация через `users.rustore_topics.publish` с `notification`/`data`/`android` (`ttl="3600s"`, `android.notification` содержит `title`, `body`, `channel_id="mg_notifications"` — Topics API требует `title`/`body` при наличии этой секции). Обязательные поля `data` (все строки): `topic`, `sender`, `type="reminder"`, `task_id`, `deadline`, `is_late`. Flutter-плагин `flutter_rustore_push` не пробрасывает `RemoteMessage.from`, поэтому маршрутизация идёт через `data["topic"]`. Дедупликация в приложении — по `(topic, task_id, deadline)`. **Перед публикацией перепроверять `attempt.task.owner.fcm_notifications`**: если флаг выключен, записать `failed` с текстом «Канал RuStore отключён пользователем» и не отправлять. Ретраи — только 429/5xx/сеть; 400/403 терминальные.
- `send_push_channel_control(user_id, control_type)` — publish в `user.push_topic` **без секции `notification`**, но с `android.ttl`. В `data`: `type="channel_disabled"`, `v="1"`, `topic`, `sender`. Attempted не создаётся. MobileGateway по этому сообщению полностью удаляет канал и его историю; вернуть канал можно только повторным сканированием QR. Запускается из `disable_channel`.

Удаляем: `subscribe_rustore_topic`, `unsubscribe_rustore_token`, `sync_rustore_subscriptions`, `send_rustore_notification_to_tokens`.

`users/rustore_topics.py` оставляем только с `publish()` (и базовыми хелперами); `subscribe()`/`unsubscribe()` серверу больше не нужны.

## 7. Оркестратор

`ReminderNotificationService._process_new_reminders()`:

- блок RuStore: `if task.owner.fcm_notifications and task.owner.push_topic:` → `_enqueue_notification(..., celery_task=send_rustore_notification, delivery_kwargs={"push_topic": ..., ...})`;
- никаких запросов к `RustoreDevice` и токенам;
- дедупликация через `NotificationAttempt(task, channel, scheduled_for)` сохраняется;
- при выключенном флаге attempt не создаётся.

## 8. Тесты

- `users/tests.py`: генерация канала, confirm валидным/невалидным кодом, повторный confirm тем же кодом, throttle, topic и `sender` в ответе; включение/выключение галочки через `/me/` и веб-профиль; ротация при повторном включении; `channel_disabled` control-задача.
- `daily/tests.py`: публикация в `push_topic`, payload (`title`, `body`, `data` с `topic`/`sender`/`type`/`task_id`/`deadline`/`is_late`, `ttl=3600s`), флаговая проверка перед отправкой, data-only control-сообщение с `topic`/`sender` и `ttl`, ретраи 429/5xx, терминальные 400/403, отсутствие attempt при выключенном флаге.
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
4. В профиле включить галочку → появился QR с `payload.sender="Daily Journal"` → отсканировать в MobileGateway → confirm вернул `push_topic` и `sender` → приложение сверило sender и подписалось.
5. Создать задачу с напоминанием на 1–2 минуты вперёд → пуш пришёл с `data.topic`/`data.sender` → в БД `NotificationAttempt(channel="rustore", status="sent")`.
6. Снять галочку → control `channel_disabled` с `topic`/`sender`, приложение полностью удалило канал и историю, новых пушей нет.
7. Поставить галочку снова → новый `push_topic` и код, новый QR; старый топик не используется.

## 11. Вне scopes

- Deep link по пушу не делается.
- Replay пропущенных напоминаний при повторном включении не делается.
- Отдельная кнопка «отозвать доступ» не делается.

## 12. Чек-лист серверной части

- QR содержит `payload.sender` (`Daily Journal`, ≤ 30 символов, стабильный).
- Confirm возвращает `push_topic` и `sender`; MobileGateway сверяет их.
- Каждый push содержит `data.topic`, `data.sender`, `data.type`, `data.task_id`; для напоминания — также `deadline` и `is_late`.
- `channel_disabled` — data-only, с `topic` и `sender` и `android.ttl`.
- Повторное включение создаёт новый topic/код/QR; старый topic не используется.
- `sender` и топики уникальны между серверными приложениями; префикс топика `dj_`.
- S2S-токен не попадает в QR, логи и мобильное приложение.
- TTL 1 час, JWT для confirm не нужен, ошибки 400/429/5xx обрабатываются как согласовано, deep link не используется.

## 13. Фактическая реализация (12.12.2026)

- Добавлены поля `CustomUser.push_topic`, `push_activation_code`, `push_confirmed_at`; модель `RustoreDevice` удалена (`users/0009`). Существующим пользователям с включённой галочкой каналы созданы data-миграцией.
- Удалены token API, подписные/реконсиляционные Celery-задачи, env `RUSTORE_DELIVERY_MODE`/`RUSTORE_RECONCILE_ENABLED` и `PeriodicTask` (`daily/0020`).
- `users/push_channel.py`: генерация, confirm, ротация, отключение, QR-конверт и PNG; общая для веб-формы и `/me/` функция `apply_notifications_change`.
- `POST /users/api/v1/push-channel/confirm/` — `AllowAny`, без JWT, лимит 10 запросов/час на IP (`users/throttles.py`).
- `GET /users/push-channel/qr/` — PNG для авторизованного владельца, заголовок `Cache-Control: no-store`; галочка больше не является условием показа (см. раздел 14).
- Отличие от плана: `send_push_channel_control(user_id, control_type, push_topic=None)` принимает топик явно. Иначе отложенный `on_commit`-колбэк мог бы отправить `channel_disabled` в уже ротированный топик.
- Endpoint в QR строится из `PUSH_CHANNEL_BASE_URL` (по умолчанию `https://194.58.223.7`) — это `server_name` nginx и хост TLS-сертификата. Домен `burm-server.com` не резолвится, хотя и остаётся в whitelist MobileGateway.
- Зависимость `qrcode` добавлена в `pyproject.toml` и lock-файл.
- Проверки: `ruff check .`, `poetry run pytest -q` (106 passed), `makemigrations --check --dry-run`, `manage.py check`, `spectacular --validate` — зелёные. AST-аудит docstrings новых функций/классов — без пропусков.

## 14. Подключение кнопками вместо ручной галочки (12.12.2026)

По просьбе пользователя интерфейс профиля переработан:

- Галочка `fcm_notifications` в веб-профиле стала read-only индикатором и удалена из полей `UserProfileForm`. Приложение выставляет её через `confirm` (сервер ставит `fcm_notifications=True` и `push_confirmed_at`).
- В профиле редактируемая галочка «Push-уведомления в Rustore» с пояснением «Получать уведомления в Mobilegateway.». При включении открывается окно `#pushConnectModal` с QR-кодом и ссылкой (паршиал `users/partials/push_connect_artifacts.html`) и отсчётом 180 → 0 секунд. Подтверждение от MobileGateway закрывает окно и оставляет галочку; истечение времени или закрытие окна снимает галочку и вызывает `disconnect/`. Повторное нажатие на включённую галочку тоже вызывает `disconnect/`.
- Новые API: `POST /users/api/v1/push-channel/connect/`, `GET /users/api/v1/push-channel/status/`, `POST /users/api/v1/push-channel/disconnect/`.
- QR-конверт дополнен полями `payload.wait_endpoint`, `payload.wait_until` и `payload.poll_interval_ms`. `expires_at` остаётся `null`: 180 секунд — только окно ожидания интерфейса, а не срок жизни кода.
- Браузер опрашивает статус каждые 2,5 секунды, пока открыто окно подключения (без long polling, чтобы не занимать sync-воркеры gunicorn и не упираться в таймаут nginx). По истечении 180 секунд окно закрывается, галочка снимается и код инвалидируется; кнопки «Продлить» нет.
- Второй способ: `GET /users/push-channel/link/?d=<base64url конверта>`; приложение декодирует `d` и использует тот же обработчик `push_channel_confirm`. Страница в браузере показывает тот же QR.
- «Отмена» в модалке только закрывает её; для отключения есть отдельная кнопка, которая очищает код и отправляет `channel_disabled`. Следующее подключение создаёт новый канал.
- Контракт для разработчиков MobileGateway обновлён в `docs/mobilegateway.md`.

## 15. Переход на конверт v4 (15.12.2026)

Серверная часть Daily Journal переведена на конверт v4 (`C:\My_projects\MIB_server\docs\push-channel-envelope-v4.md`):

- QR и ссылка больше не несут секрета: вместо `code`, `sender`, `push_topic`, `wait_*` в них лежит подписанная заявка (`v=4`, `provider`, `endpoint`, `request_id`, `expires_at` с TTL 170 с), публичный `cert` провайдера (`kid=dj-sign-1`) и две подписи: `cert_sig` офлайн root-ключом и `sig` конверта ключом провайдера.
- Endpoint остаётся `/users/api/v1/push-channel/confirm/`, хост — из `PUSH_CHANNEL_BASE_URL`. Изменён только протокол: запрос несёт `request_id` и proof с удостоверением устройства (`device_id`, `identity`, `timestamp`, `nonce`, `sig`), ответ подписан ключом провайдера и содержит `push_topic` и `sender`. Повтор заявки — 409.
- Удостоверение устройства проверяется локально по root → intermediate → identity и кэшу отзывов; identity-сервис в момент подтверждения не вызывается. intermediate и отзывы обновляет PeriodicTask `daily.tasks.refresh_identity_trust`; `IDENTITY_ISSUER_SIG` служит fallback до первой загрузки кэша.
- Модели `PushChannelRequest` (заявка, связь с аккаунтом) и `IdentityNonce` (replay-защита), миграция `users/0011` обнуляет все каналы v3 — пользователи подключаются заново.
- Push-сообщения больше не несут `sender` в `data`: канал ищется по `topic`, имя хранится в записи приложения. `channel_disabled` содержит `topic` + `provider`.
- Тесты: 109 passed, `ruff check .` чисто.

## 16. Доверенное устройство (16.12.2026)

Реализовано требование `docs/trusted-device-instruction.md`:

- В `CustomUser` добавлено поле `trusted_device_id` (`dev_<32 hex>`, хранится в нижнем регистре, миграция `users/0012`). Пользователь копирует device_id из MobileGateway и указывает его в профиле; форма и `/api/v1/me/` редактируют поле свободно, формат проверяется только при выдаче QR (`users/device_id.py`).
- `create_request()` без валидного `trusted_device_id` возвращает `device_id_required` и не создаёт заявку. Ответы API несут `{"error": ..., "detail": ...}`.
- В `confirm_channel()` добавлены проверки `identity.device_id == proof.device_id` (`identity_mismatch`, 403) и `proof.device_id == trusted_device_id` (`device_not_allowed`, 403) **до** пометки `request_id` использованным: мошенник, перехвативший QR, не сжигает заявку жертвы. Неизвестная заявка — 404 `unknown_request`, истёкшая — 400 `expired`.
- При смене `trusted_device_id` ротация канала не делается; если поле изменено после генерации QR, подтверждение старым QR вернёт `device_not_allowed` — пользователь генерирует QR заново. История device_id не хранится.
- Формат конверта v4, `cert`/`cert_sig`, endpoint внутри подписанного конверта и push-сообщения не изменились (подтверждён вариант A — без pinning адреса в клиенте).
- Тесты: 114 passed, `ruff check .` чисто.

## 17. Подпись proof включает request_id (17.12.2026)

Исправление по `docs/v4-proof-signature-fix.md`:

- `PushChannelConfirmAPIView` кладёт `request_id` в `proof`; подпись Ed25519 устройства считается по каноническому JSON **всего тела без `sig`**, включая `request_id`. Это привязывает proof к конкретной заявке/QR и симметрично подписанному ответу провайдера.
- Проверка только строгая: подпись без `request_id` и proof с подменённым `request_id` отклоняются. Переходного режима нет; клиент обязан подписывать proof вместе с `request_id`.
- `confirm_channel()` дополнительно отклоняет proof с подменённым `request_id`. Тесты: 117 passed, `ruff check .` чисто.
