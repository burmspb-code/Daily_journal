---
title: Подключение Push-уведомлений
status: active
created: 2026-12-15
---

## Цель
Подключить push-уведомления в Daily Journal для мобильных пользователей.

## Решено
Пока не зафиксировано. Базовая схема уже реализована в закрытой теме FCM: RuStore Push с QR-активацией канала в MobileGateway, секретный топик и подпись конверта Ed25519.

## Сделано
- Новая тема создана 15.12.2026.
- Изучена текущая схема подключения push: сервер не хранит токены, выдаёт секретный `push_topic` (`dj_<hash>`) и многоразовый код; MobileGateway сканирует подписанный Ed25519 QR/ссылку, вызывает `confirm/` и подписывается через RuStore SDK сам.
- Изучены API `confirm/`, `connect/`, `status/`, `disconnect/`, генерация QR (`users/push_channel.py`), публикация напоминаний и `channel_disabled` через Topics API (`daily/tasks.py`, `users/rustore_topics.py`), UI-логика окна на 180 секунд с опросом каждые 2,5 с (`profile.js`).
- Изучена спецификация v4 (`MIB_server/docs/push-channel-envelope-v4.md`), инструкция Identity Service и руководство для потребителей, а также серверная документация `identity-service.txt`: сервис развёрнут на `https://identity.mibdev.crazedns.ru`, root и intermediate (`iss-1`) опубликованы и проверены, E2E-потоки enroll/renew/pair/revoke проходят; сервис не знает форматы конвертов приложений.
- 15.12.2026 подготовлен боевой `cert`/`cert_sig` провайдера `daily_journal`, `kid=dj-sign-1`: публичная часть — `MIB_server/docs/daily-journal-push-cert.json`, приватный ключ провайдера — у администратора вне репозиториев, передаётся в Daily Journal по защищённому каналу. Тестовый конверт v4 с этим сертификатом проходит проверку реального парсера MobileGateway.

## Блокировка
`cert` + `cert_sig` провайдера готовы (см. `MIB_server/docs/daily-journal-push-cert.json`, `kid=dj-sign-1`). Осталось согласовать endpoint и хост подтверждения, границы работ (только Daily Journal или также MobileGateway и identity-сервис), судьбу каналов v3 и привязку `request_id` к аккаунту; получить приватный ключ провайдера от администратора. Адрес identity-сервиса, root-ключ и intermediate (`iss-1`) уже известны, сервис развёрнут и проверен.

## Следующий шаг
Получить минимальный набор данных (п.1, п.3, п.5 из запроса) и спроектировать изменения Daily Journal под v4.

## Файлы
- `docs/fcm-plan.md`, `docs/mobilegateway.md`, `docs/deployment.md`, `docs/decisions.md`
- Код: `users/push_channel.py`, `users/views.py`, `users/serializers.py`, `users/urls.py`, `users/models.py`, `users/rustore_topics.py`, `users/throttles.py`, `config/settings.py`, `daily/services.py`, `daily/tasks.py`, `static/daily/js/profile.js`, `users/templates/users/partials/push_connect_artifacts.html`

## Затронутые темы
- FCM (`closed/fcm.md`) — реализованный push-канал через RuStore и MobileGateway; новая тема продолжает это направление.

## Связи
- FCM (15.12): создана новая тема по подключению push-уведомлений на базе реализованной QR-активации; статус той темы не менялся.
