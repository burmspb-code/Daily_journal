# Инструкция для разработчика MobileGateway

Документ описывает контракт между **Daily Journal** и отдельным приложением **MobileGateway** (Android) для push-уведомлений через RuStore Push.

Статус: контракт согласован, реализация серверной части выполняется в отдельной сессии. См. `docs/fcm-plan.md`.

## 1. Принцип работы

- Daily Journal **не знает push-токены устройств** и не регистрирует их у себя.
- На стороне Daily Journal для пользователя создаётся секретный канал RuStore (`push_topic`) и код активации.
- Пользователь сканирует QR-код в MobileGateway. QR содержит адрес endpoint подтверждения и код, но не сам топик.
- MobileGateway подтверждает код серверу, получает `push_topic` и подписывается на него через RuStore Push SDK.
- Daily Journal публикует напоминания только в топик этого пользователя.

Код активации можно сканировать на нескольких устройствах — все они подписываются на один и тот же топик.

## 2. Формат QR-кода

Все QR-коды Daily Journal имеют один и тот же «конверт». Различаются только `action` и содержимое `payload`:

```json
{
  "v": 1,
  "action": "push_channel_confirm",
  "endpoint": "https://194.58.223.7/users/api/v1/push-channel/confirm/",
  "payload": {
    "code": "djact_a3f9c1...",
    "expires_at": null
  }
}
```

### Поля конверта

| Поле | Назначение |
|---|---|
| `v` | Версия формата. Сейчас поддерживается `1`. |
| `action` | Действие, которое нужно выполнить. Сейчас только `push_channel_confirm`. |
| `endpoint` | Полный HTTPS-адрес, куда приложение обращается для выполнения действия. |
| `payload` | Параметры конкретного действия. Для `push_channel_confirm` — `code` и опционально `expires_at`. |

Такой формат позволяет приложению **одинаково разбирать любые QR-коды**: парсер проверяет конверт, а затем передаёт `payload` обработчику, выбранному по `action`. Когда появятся новые действия, менять парсер не нужно — добавляется новый обработчик.

### Требования к приложению

1. Проверить `v == 1`; неизвестную версию отклонить с сообщением «обновите приложение».
2. Проверить `action` по whitelist; неизвестное действие не выполнять.
3. Проверить, что `endpoint` использует **HTTPS** и его хост входит в список разрешённых:
   - `194.58.223.7`
   - `burm-server.com`
   
   Нельзя стучаться на произвольный адрес из QR.
4. Проверить `payload` на обязательные поля для выбранного `action`. Для `push_channel_confirm` обязателен `code`.
5. Если `expires_at` задан и время истекло — попросить пользователя заново показать QR в профиле Daily Journal.
6. Код активации — секрет. Не логировать его целиком и не включать в аналитику.

### Единый обработчик (псевдокод)

```kotlin
val env = decodeEnvelope(scannedText)

require(env.v == 1) { "Неизвестный формат QR" }
require(env.action in SUPPORTED_ACTIONS) { "Неизвестное действие" }
require(env.endpoint.isHttpsAndAllowed()) { "Недоверенный адрес" }

HANDLERS[env.action]!!(env.endpoint, env.payload)
```

Для `push_channel_confirm` обработчик делает `POST <endpoint>` с `{"code": payload.code}` и подписывается на полученный `push_topic`.

## 3. Подтверждение канала

```
POST <endpoint из QR>
Content-Type: application/json

{"code": "djact_a3f9c1..."}
```

Успешный ответ:

```json
{
  "detail": "Канал подтверждён.",
  "push_topic": "dj-a3f9c1..."
}
```

Возможные ошибки:

- `400` — невалидный или отозванный код;
- `429` — слишком много попыток (повторить с задержкой);
- `5xx` / сетевой сбой — повторить с экспоненциальной задержкой.

JWT не нужен: секретом является код.

## 4. Подписка через SDK

После успешного confirm:

```kotlin
RuStorePushClient.subscribeToTopic(pushTopic)
    .addOnSuccessListener {
        // сохранить канал как активный
    }
    .addOnFailureListener { throwable ->
        // показать ошибку, предложить повторить
    }
```

Если в приложении уже сохранён другой топик для того же аккаунта Daily Journal:

```kotlin
RuStorePushClient.unsubscribeFromTopic(oldTopic)
RuStorePushClient.subscribeToTopic(newTopic)
```

Старый топик может остаться подписанным на устройстве — это безвредно, так как сервер туда больше не пишет, но лучше отписываться явно.

## 5. Хранение состояния

Для каждого канала хранить локально:

- `topic` — из ответа confirm;
- `accountId` — идентификатор аккаунта Daily Journal (если приложение поддерживает несколько аккаунтов);
- `status` — `active | disabled`;
- `createdAt`.

Код активации после успешного confirm можно не хранить: он понадобится только при повторном сканировании QR.

## 6. Получение уведомлений

Сервис, наследующий `RuStoreMessagingService`. Канал определяется **только** через `message.data["topic"]`: нативный Kotlin SDK отдаёт поле `from`, но Flutter-плагин `flutter_rustore_push` его не пробрасывает, поэтому контракт не зависит от этого поля.

```kotlin
class MessagingService : RuStoreMessagingService() {
    override fun onMessageReceived(message: RemoteMessage) {
        // 1. Взять topic = message.data["topic"] и сверить со списком сохранённых каналов
        // 2. Обработать data-only служебные сообщения
        // 3. Для обычных пушей — добавить запись в список уведомлений
    }

    override fun onNewToken(token: String) {
        // Ничего не отправляем на сервер: Daily Journal не хранит токены
    }

    override fun onDeletedMessages() {
        // Пуши истекли (TTL 1 час). Можно обновить список через tasks API
        // Daily Journal, если приложение к нему имеет доступ.
    }

    override fun onError(errors: List<RuStorePushClientException>) {
        // UnauthorizedException, HostAppNotInstalledException и т.п.
    }
}
```

### Обычный push

```json
{
  "notification": {
    "title": "Напоминание — Daily Journal",
    "body": "⏰ Время выполнить задачу!\n\nЗадача: Позвонить в банк\nДедлайн: 2026-12-12 14:30"
  },
  "data": {
    "task_id": "123",
    "type": "reminder",
    "deadline": "2026-12-12 14:30",
    "is_late": "0",
    "topic": "dj-a3f9c1..."
  }
}
```

- Если секция `notification` есть, RuStore SDK показывает системное уведомление сам.
- Приложение должно добавить запись в **свой список уведомлений**, используя `task_id`, `deadline`, `is_late`.
- Дедупликация: по `(topic, task_id, deadline)`.
- Deep link не используется: тап открывает список уведомлений внутри MobileGateway.
- Поле `data["topic"]` содержит имя топика — по нему пуш относится к нужному аккаунту/каналу. Значение обязательно должно быть в списке сохранённых приложением каналов; сообщения с неизвестным `topic` игнорируются.

### Служебное сообщение

```json
{"data": {"type": "channel_disabled", "v": "1", "topic": "dj-a3f9c1..."}}
```

Секции `notification` нет, поэтому системный пуш **не показывается**, но `onMessageReceived` вызывается. Приложение должно:

1. Пометить канал как `disabled`;
2. Вызвать `unsubscribeFromTopic(topic)`;
3. Убрать канал из активного списка в UI.

Сообщения `channel_enabled` не отправляется: при повторном включении галочки Daily Journal генерирует **новый** канал и показывает новый QR — его нужно отсканировать заново.

## 7. Отключение и повторное включение в Daily Journal

| Действие в Daily Journal | Что видит MobileGateway |
|---|---|
| Галочка снята | `channel_disabled` → канал отписан и скрыт |
| Галочка поставлена снова | Новый QR → нужно отсканировать и подписаться на новый топик |
| Старый QR после повторного включения | Не работает: сервер в старый топик не пишет |

Приложение должно на каждом запуске переподписываться на все сохранённые каналы со статусом `active` — это лечит случай, когда `channel_disabled` не дошёл (устройство было offline дольше TTL 1 час).

## 8. Окружение устройства

- Установлен RuStore (или другой дистрибьютор пушей экосистемы VK); проверять через `RuStorePushClient.checkPushAvailability()`.
- Пользователь авторизован в RuStore.
- Для Android 13+ запрошено разрешение `POST_NOTIFICATIONS`.
- Разрешена фоновая работа RuStore (иначе пуши приходят с задержкой).
- Package name и подпись сборки совпадают с проектом в консоли RuStore.

## 9. Обработка ошибок SDK

- `UnauthorizedException` — пользователь не авторизован в RuStore; предложить войти.
- `HostAppNotInstalledException` — RuStore не установлен.
- `HostAppBackgroundWorkPermissionNotGranted` — не критично, пуши будут с задержкой.
- `SdkIsNotInitializedException` — убедиться, что `RuStorePushClient.init()` вызван в `Application.onCreate()` до вызовов SDK.

## 10. Чек-лист проверки интеграции

1. Сканировать QR из профиля Daily Journal.
2. Убедиться, что confirm вернул `push_topic` и подписка прошла успешно.
3. Создать в Daily Journal задачу с напоминанием на 1–2 минуты вперёд.
4. Получить пуш, увидеть запись в списке MobileGateway.
5. Проверить дедупликацию при повторном получении того же `task_id`+`deadline`.
6. Снять галочку в Daily Journal → придти `channel_disabled`, канал скрыт, новых пушей нет.
7. Поставить галочку снова → старый QR не работает, новый QR подписывается.
8. Отсканировать один QR на двух устройствах → оба получают пуши (ожидаемо).
