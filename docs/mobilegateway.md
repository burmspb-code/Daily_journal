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

QR — JSON:

```json
{
  "v": 1,
  "endpoint": "https://194.58.223.7/users/api/v1/push-channel/confirm/",
  "code": "djact_a3f9c1..."
}
```

Требования к приложению:

1. Проверить `v == 1`.
2. Проверить, что `endpoint` использует **HTTPS** и его хост входит в список разрешённых:
   - `194.58.223.7`
   - `burm-server.com`
   
   Нельзя стучаться на произвольный адрес из QR.
3. Код активации — секрет. Не логировать его целиком и не включать в аналитику.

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

Сервис, наследующий `RuStoreMessagingService`:

```kotlin
class MessagingService : RuStoreMessagingService() {
    override fun onMessageReceived(message: RemoteMessage) {
        // 1. Определить канал по message.from (для топика — это имя топика)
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
    "is_late": "0"
  }
}
```

- Если секция `notification` есть, RuStore SDK показывает системное уведомление сам.
- Приложение должно добавить запись в **свой список уведомлений**, используя `task_id`, `deadline`, `is_late`.
- Дедупликация: по `(topic, task_id, deadline)`.
- Deep link не используется: тап открывает список уведомлений внутри MobileGateway.
- Поле `message.from` для сообщений из топика содержит имя топика —使用它, чтобы отнести пуш к нужному аккаунту.

### Служебное сообщение

```json
{"data": {"type": "channel_disabled", "v": "1"}}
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
