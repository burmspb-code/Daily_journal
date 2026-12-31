# Инструкция для разработчика MobileGateway (конверт v4)

Контракт между Daily Journal и приложением MobileGateway для push-уведомлений через RuStore Push. Серверная часть Daily Journal переведена на конверт v4 15.12.2026. План перехода — `docs/fcm-plan.md`, деплой — `docs/deployment.md`, спецификация конверта — `C:\My_projects\MIB_server\docs\push-channel-envelope-v4.md`.

## 1. Принцип работы

- Пользователь явно указывает в профиле Daily Journal `device_id` своего устройства (`dev_` + 32 hex, кнопка «Скопировать» есть в MobileGateway). Без заполненного поля QR не выдаётся (`device_id_required`).
- Daily Journal **не знает push-токены устройств** и не хранит коды активации.
- В профиле пользователь включает галочку «Push-уведомления в Rustore». Сервер создаёт секретный `push_topic` (`dj_<hash>`) и одноразовую заявку `request_id` (TTL 170 секунд), показывает QR и ссылку.
- QR и ссылка несут **один и тот же подписанный конверт v4**: подписанную заявку и публичный сертификат провайдера. Секретов внутри нет — ни кода, ни топика, ни `sender`.
- MobileGateway проверяет конверт локально (без вызова identity-сервиса), шлёт на `endpoint` proof с удостоверением устройства, получает подписанный ответ с `push_topic` и `sender` и подписывается на топик через RuStore SDK.
- Daily Journal публикует напоминания только в топик пользователя; канал находится в приложении по `data["topic"]`, имя берётся из сохранённой записи канала.
- `sender` в `data` push-сообщений больше не передаётся.

## 2. Формат конверта v4

```json
{
  "v": 4,
  "action": "push_channel_confirm",
  "provider": "daily_journal",
  "endpoint": "https://journal.mibdev.crazedns.ru/users/api/v1/push-channel/confirm/",
  "request_id": "<secrets.token_urlsafe(24)>",
  "expires_at": "2026-12-15T18:10:00Z",
  "cert": {
    "provider": "daily_journal",
    "kid": "dj-sign-1",
    "pub_key": "VrDBUleMZR2Z0nInVAIKQ6ZdC85Yi5nPqMJNFWrK4Cg",
    "expires_at": "2027-12-15T00:00:00Z"
  },
  "cert_sig": "<подпись cert офлайн root-ключом>",
  "sig": "<подпись конверта ключом провайдера>"
}
```

Поля:

| Поле | Правило |
|---|---|
| `v` | всегда `4` |
| `action` | всегда `push_channel_confirm` |
| `provider` | `daily_journal`; совпадает с `cert.provider` |
| `endpoint` | HTTPS-адрес подтверждения, входит в подпись конверта |
| `request_id` | одноразовый ID заявки, не секрет; TTL 170 секунд |
| `expires_at` | ISO 8601 с `Z`; срок жизни заявки |
| `cert` | публичный Ed25519-ключ провайдера |
| `cert_sig` | подпись канонического JSON `cert` офлайн root-ключом |
| `sig` | подпись канонического JSON конверта **без `sig`** ключом `cert.pub_key` |

Каноническая сериализация для всех подписей: `json.dumps(doc_without_sig, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`, подпись — Ed25519, URL-safe base64 без `=`.

**QR** — сырой канонический JSON конверта (не base64). **Ссылка**: `https://<хост>/users/push-channel/link/?d=<base64url(JSON-конверт)>`, тот же конверт.

Проверки конверта приложением:

1. `v == 1` удостоверения и `v == 4` конверта; `action` и `provider` из whitelist.
2. `cert.provider == provider`; `cert_sig` проверяется вшитым root-ключом (`xcQe-5ODL-_RohRyVa6JUKNtC8GHnrBfrdSoJTQdOUs`).
3. `endpoint` — HTTPS, хост из whitelist (сейчас `journal.mibdev.crazedns.ru`, ранее `194.58.223.7`).
4. `expires_at` не истёк; `request_id` уникален.
5. `sig` проверяется ключом `cert.pub_key`. В подпись входят `cert` и `cert_sig` — вырезать или подменить их нельзя.
6. identity-сервис в момент проверки **не вызывается**: intermediate (`iss-1`) и список отзывов кэшируются заранее.

## 3. Подтверждение канала

```http
POST <endpoint из конверта>
Content-Type: application/json

{
  "request_id": "<из конверта>",
  "device_id": "dev_...",
  "identity": { ...удостоверение устройства... },
  "timestamp": "2026-12-15T18:09:30Z",
  "nonce": "<случайная строка>",
  "sig": "<подпись Ed25519 ключом устройства>"
}
```

Подпись запроса — по каноническому JSON **всего тела без `sig`**, включая `request_id`. Удостоверение выдаётся identity-сервисом (`POST /identity/enroll`), проверяется локально по цепочке root → intermediate → device identity и списку отзывов. Подпись без `request_id` и proof с подменённым `request_id` отклоняются — переходного режима нет.

Ответ 200:

```json
{
  "v": 1,
  "provider": "daily_journal",
  "push_topic": "dj_a3f9c1...",
  "sender": "Daily Journal",
  "request_id": "<из запроса>",
  "issued_at": "2026-12-15T18:09:31Z",
  "sig": "<подпись Ed25519 ключом провайдера>"
}
```

Клиент обязан проверить `sig` ответа ключом `cert.pub_key` и только после этого вызывать `subscribe_topic(push_topic)`. Коды ошибок (в теле `{"error": "<код>", "detail": "..."}`):

| Код | HTTP | Detail | Когда |
|---|---|---|---|
| `unknown_request` | 404 | Неизвестная заявка | нет записи с таким `request_id` |
| `expired` | 400 | Срок заявки истёк | TTL 170 секунд |
| `invalid_proof` | 401 | Неверная подпись/time/nonce | proof не прошёл проверку |
| `identity_mismatch` | 403 | Удостоверение выдано другому устройству | `identity.device_id != proof.device_id` |
| `device_not_allowed` | 403 | Устройство не доверенное | `proof.device_id != trusted_device_id` аккаунта |
| `already_used` | 409 | Заявка уже использована | повтор того же `request_id` |
| `device_id_required` | 400 | Сначала укажите device_id в настройках | поле пустое при генерации QR |
| throttle | 429 | — | лимит 10 запросов/час на IP |

`detail` показывается пользователю как есть. JWT не нужен. Важно: при `device_not_allowed` и `identity_mismatch` заявка **не помечается использованной** — легитимный пользователь может отсканировать тот же QR своим устройством.

Сервер после успешного confirm выставляет `fcm_notifications=True` и `push_confirmed_at`. Веб-профиль опрашивает `GET /users/api/v1/push-channel/status/` каждые 2,5 секунды до 170 секунд; увидев `connected`, закрывает окно. Хранить `code` больше не нужно — его нет.

## 4. Подписка и хранение

После проверки ответа: `RuStorePushClient.subscribeToTopic(push_topic)`. Если для аккаунта уже сохранён другой топик — явно `unsubscribeFromTopic(oldTopic)` перед подпиской. Старый топик безвредно оставить подписанным: сервер туда не пишет.

Локально на устройстве хранить: `topic`, `sender` (из ответа), `accountId`, `status=active`, `createdAt`. `sender` используется как подпись канала в UI и как ключ, но **не** для фильтрации пушей. При каждом запуске переподписываться на все активные каналы — это лечит случай, когда `channel_disabled` не дошёл за TTL 1 час.

## 5. Получение уведомлений

Канал определяется **только** через `message.data["topic"]`: Flutter-плагин `flutter_rustore_push` не пробрасывает нативное поле `from`.

Обычный push:

```json
{
  "notification": {
    "title": "Напоминание — Daily Journal",
    "body": "..."
  },
  "data": {
    "topic": "dj_a3f9c1...",
    "provider": "daily_journal",
    "type": "reminder",
    "task_id": "123",
    "deadline": "2026-12-12 14:30",
    "is_late": "0"
  },
  "android": {
    "ttl": "3600s",
    "notification": {
      "title": "Напоминание — Daily Journal",
      "body": "...",
      "channel_id": "mg_notifications"
    }
  }
}
```

- `android.notification.channel_id` обязателен и равен `mg_notifications`: канал `IMPORTANCE_HIGH` в MobileGateway, иначе RuStore SDK показывает уведомление только в шторке, без heads-up-баннера, звука и вибрации. В `message.notification` поле `channel_id` не поддерживается и молча игнорируется API.
- **Topics API требует в `android.notification` поля `title` и `body`** (те же значения, что в `message.notification`): без них публикация отклоняется с `HTTP 400 BAD_REQUEST: message.android.notification: title is a required field, ... body is a required field`, и уведомление не приходит даже в шторку.
- `android.ttl` задаётся в формате duration (`"3600s"`); `"1h"` неверный формат.
- Обязательные поля `data`: `topic`, `task_id`, `type`. Опциональные: `deadline`, `is_late`, `source`, любые другие — попадают в `extra`.
- `sender` в `data` отсутствует: имя берётся из записи канала, найденной по `topic`.
- Дедупликация: по `(topic, task_id, deadline)`. Deep link не используется — тап открывает список уведомлений в MobileGateway.
- Персональные данные не класть в `notification` — RuStore видит содержимое, оно отображается на экране блокировки.

`channel_disabled` — data-only, без `notification`:

```json
{"type": "channel_disabled", "v": "1", "topic": "dj_a3f9c1...", "provider": "daily_journal"}
```

Приложение удаляет канал по `topic` + `provider`, вызывает `unsubscribeFromTopic(topic)` и убирает канал из UI. Вернуть канал можно только повторным подключением — сообщений `channel_enabled` нет.

## 6. Отключение и повторное включение

| Действие в Daily Journal | Что видит MobileGateway |
|---|---|
| Повторное нажатие кнопки подключения без отключения | Тот же `request_id`, можно подключить второе устройство, пока не истёк TTL |
| Нажата кнопка «Отключить» | data-only `channel_disabled`; канал и история удалены, отписка, заявка инвалидирована |
| Снова подключиться | Новый топик, новый `request_id`, новый QR/ссылка |

Старый QR после отключения или истечения TTL не работает: сервер не принимает «просроченную» заявку и в старый топик не пишет.

## 7. Окружение и ошибки SDK

- Установлен RuStore, пользователь авторизован, для Android 13+ запрошено `POST_NOTIFICATIONS`, разрешена фоновая работа.
- `UnauthorizedException` — войти в RuStore; `HostAppNotInstalledException` — установить RuStore; `HostAppBackgroundWorkPermissionNotGranted` — пуши с задержкой; `SdkIsNotInitializedException` — вызвать `RuStorePushClient.init()` в `Application.onCreate()`.
- Конверт с неверной подписью или подменённым `endpoint` отклоняется; в диагностике пишется причина, `request_id` в логи не попадает.

## 8. Чек-лист интеграции

1. Включить галочку в профиле → QR и ссылка с `v=4`, `provider=daily_journal`, `cert.kid=dj-sign-1`, `expires_at` через 170 секунд; в конверте нет кода, топика, `sender`.
2. Проверить `cert_sig` root-ключом и `sig` ключом `cert.pub_key`; проверить HTTPS и хост.
3. Зарегистрировать устройство в identity-сервисе, получить удостоверение, отправить proof на `endpoint`.
4. Получить подписанный ответ, сверить `sig`, подписаться на `push_topic`; окно в браузере закрылось само.
5. Создать задачу с напоминанием на 1–2 минуты → пуш с `data.topic`/`data.provider`, запись в `NotificationAttempt(channel="rustore", status="sent")`.
6. Повторно нажать галочку → `channel_disabled`, канал и история удалены, новых пушей нет.
7. Снова включить → старый QR не работает, новый подписывается.
8. Один QR на двух устройствах → оба получают пуши (ожидаемо).
9. Секреты (`PUSH_CHANNEL_SIGNING_KEY`, S2S-токен) не светятся в QR, логах и приложении.
