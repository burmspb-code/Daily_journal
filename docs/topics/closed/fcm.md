---
title: FCM
status: closed
created: 2026-12-10
---

## Итог

Реализован push-канал Daily Journal через RuStore Push с QR-активацией в MobileGateway:
- Канал секретный: пользователь выбирает способ «MobileGateway» галочкой, сервер генерирует `push_topic` и код.
- QR-конверт подписан Ed25519 (`kid=mg1`), код в payload, endpoint — `https://194.58.223.7/users/api/v1/push-channel/confirm/`.
- Веб-интерфейс: галочка с обратным отсчётом 180 секунд, подтверждение закрывает окно, повторное нажатие отключает канал.
- Публикация только в секретный топик, `channel_disabled` как data-only, повторная проверка флага.
- Удалены `RustoreDevice`, token API, подписные/реконсиляционные задачи и env.
- Все 109 тестов зелёные, документация обновлена.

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

- Реализована **финальная** схема подключения по QR/ссылка через галочку в профиле по `docs/fcm-plan.md` (разделы 13–14):
  - поля `push_topic`, `push_activation_code`, `push_confirmed_at` в `CustomUser` (`users/0009`);
  - `users/push_channel.py` — генерация, confirm, ротация, отключение, QR-конверт и PNG, два способа подключения;
  - редактируемая галочка «Push-уведомления в Rustore» открывает окно с QR и ссылкой и обратным отсчётом 180 секунд; подтверждение закрывает окно, таймаут или повторное нажатие отключает канал;
  - API: `confirm/` (AllowAny, без JWT, 10 запросов/час на IP), `connect/`, `status/` (опрос каждые 2,5 с до 60 с), `disconnect/`; QR и ссылка — web view;
  - публикация только в секретный топик, data-only `channel_disabled`, повторная проверка флага перед отправкой;
  - удалены `RustoreDevice`, token API, подписные/реконсиляционные задачи и env (`users/0009`, `daily/0020`).
- Документация обновлена: `docs/fcm-plan.md`, `docs/mobilegateway.md`, `docs/decisions.md`, `docs/deployment.md`, `docs/INDEX.md`.
- Проверки: `ruff check .`, `poetry run pytest -q` (106 passed), `makemigrations --check --dry-run`, `manage.py check`, `spectacular --validate` — зелёные.

## Блокировка

Нет.

## Следующий шаг

Деплой на VPS по `docs/deployment.md` и smoke-проверка интеграции по `docs/mobilegateway.md`: включить галочку → окно с QR и ссылкой и отсчётом 180 секунд → confirm → окно закрылось → пуш → повторное нажатие галочки → `channel_disabled` → новый канал при следующем включении.

## Файлы

- `docs/fcm-plan.md` (план), `docs/mobilegateway.md` (инструкция), `docs/decisions.md`, `docs/deployment.md`, `docs/INDEX.md`
- Код: `config/settings.py`, `config/test_settings.py`, `.env.sample`, `pyproject.toml`, `users/models.py`, `users/views.py`, `users/serializers.py`, `users/urls.py`, `users/admin.py`, `users/forms.py`, `users/tests.py`, `users/rustore_topics.py`, `users/push_channel.py`, `users/throttles.py`, `users/exceptions.py`, `users/migrations/0009`, `daily/services.py`, `daily/tasks.py`, `daily/tests.py`, `daily/migrations/0020`, `tests/factories.py`, `static/daily/js/profile.js`, `users/templates/users/partials/profile_form.html`, `users/templates/users/partials/push_connection.html`, `users/templates/users/partials/push_connect_artifacts.html`, `users/templates/users/push_channel_link.html`, `users/templates/users/includes/modals.html`

## Затронутые темы

- Почта на VPS (`closed/vps-smtp.md`) — изменены `config/settings.py`, `daily/tasks.py`, `docs/deployment.md`.

## Связи

- Почта на VPS (11.12): общие файлы `config/settings.py`, `daily/tasks.py`, `docs/deployment.md`; статус той темы не менялся.
- Подключение Push-уведомлений (15.12): создана новая тема для продолжения push-канала; статус этой темы не менялся.
- Диагностика (17.12): обновлены `docs/deployment.md` (вход через Tailscale) и `.github/workflows/deploy.yml` (отключён автодеплой по `push`); статус той темы не менялся.
- Подключение Push-уведомлений (31.12): обновлены `daily/tasks.py`, `daily/tests.py`, `docs/fcm-plan.md` и `docs/mobilegateway.md` (`channel_id: "mg_notifications"`); статус той темы не менялся.
- Подключение Push-уведомлений (31.12): обновлены `users/views.py`, `users/tests.py`, `docs/deployment.md` и `static/daily/js/profile.js` (сохранение введённого `device_id` перед connect); статус той темы не менялся.
