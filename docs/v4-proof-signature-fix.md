# Исправление: подпись proof v4 должна включать request_id

Документ для разработчика Daily Journal. Контракт описан в
`C:\My_projects\MIB_server\docs\push-channel-envelope-v4.md`.

## Проблема

`PushChannelConfirmAPIView.post()` в `users/views.py` (строки 419–422) собирает
`proof` только из полей:

```python
for key in ("device_id", "identity", "timestamp", "nonce", "sig")
```

`request_id` из `validated_data` в подписываемый proof **не попадает**, хотя
присутствует в теле запроса и используется для поиска заявки. В то же время
`verify_identity_proof()` в `users/push_channel.py` (строки 223–227) проверяет
подпись по всем полям proof, которые received, — то есть без `request_id`.

MobileGateway по спецификации подписывал proof **вместе** с `request_id`, поэтому
проверка падала с `InvalidIdentityProof("Неверная подпись запроса")`. Диагностика
на телефоне подтвердила: отпечатки ключа совпадают, локальная проверка подписи
проходит, ошибка arises только на сервере.

## Правильный контракт

Тело POST содержит `request_id` и proof. Подпись Ed25519 устройства считается по
каноническому JSON **всего тела без поля `sig`**, то есть `request_id` входит в
подпись:

```python
proof = {
    key: data[key]
    for key in (
        "request_id",
        "device_id",
        "identity",
        "timestamp",
        "nonce",
        "sig",
    )
}
```

Канонизация (не менять):

```python
json.dumps(signed, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
```

`confirm_channel(data["request_id"], proof)` продолжает получать `request_id`
отдельным аргументом — это нормально, дублирование поля в proof и аргументе
допустимо.

## Почему так правильнее

- proof криптографически привязан к конкретной заявке/QR, а не только к устройству;
- перехваченный proof нельзя подсунуть под другой `request_id` даже при сбое кэша nonce;
- симметрия с подписанным ответом провайдера, где `request_id` тоже подписан.

## Окончательный вариант

Переходного режима нет. `verify_identity_proof()` принимает **только** подпись
proof, в которую входит `request_id`. Feature flag `PUSH_PROOF_REQUIRE_REQUEST_ID`
удалён из `config/settings.py` и `.env.sample`.

MobileGateway не меняется: клиент уже подписывает proof вместе с `request_id`
по спецификации `MIB_server/docs/push-channel-envelope-v4.md`. APK пересобирать
не нужно.

## Что поправить в тестах

- `users/tests.py`: в хелперах `make_proof` / `_sign` (строки ~805 и др.) включать
  `request_id` в канонический JSON перед подписью.
- Добавить тест: proof без `request_id` отклоняется.
- Добавить тест: proof с изменённым `request_id` отклоняется.
- Добавить тест: один и тот же proof не проходит под другой заявкой.

## Чек-лист

1. `PushChannelConfirmAPIView` кладёт `request_id` в `proof`.
2. `verify_identity_proof()` проверяет подпись только по каноническому JSON с
   `request_id` и сверяет его с заявкой.
3. `ruff check .` и `pytest` в Daily Journal — зелёные.
4. Deploy на `journal.mibdev.crazedns.ru`, повторная проверка реальным QR с телефона.
