import html
import logging
import smtplib

import requests
from celery import shared_task
from django.conf import settings
from django.core.mail import send_mail
from django.utils import timezone

from daily.exceptions import RETRYABLE_STATUS_CODES, NotificationError
from daily.models import NotificationAttempt
from users import rustore_topics
from users.models import RustoreDevice

logger = logging.getLogger(__name__)

# Единый таймаут для всех исходящих HTTP-запросов к внешним сервисам
REQUEST_TIMEOUT = 15

# RuStore Push предоставляет FCM-совместимый API: один запрос на один токен.
RUSTORE_SEND_URL_TEMPLATE = "https://vkpns.rustore.ru/v1/projects/{project_id}/messages:send"


def _mask_token(token: str) -> str:
    """Возвращает хвост push-токена для безопасного вывода в логах."""
    return f"...{token[-8:]}" if len(token) > 8 else "***"


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def send_email_notification(self, attempt_id: int, to_email: str,
                            task_name: str, deadline: str,
                            is_late: bool = False) -> None:
    """Асинхронная задача отправки email-уведомления через настроенный Django email backend.

    Загружает запись NotificationAttempt по ID, отправляет письмо через
    настроенный почтовый бэкенд Django (send_mail) и фиксирует результат в БД.

    Повторяет попытку с экспоненциальной задержкой только при временных сбоях
    (сетевые таймауты, разрывы соединения и временные коды ошибок SMTP 4xx).
    Постоянные ошибки (например, ошибка авторизации или отклонение писем 5xx)
    считаются терминальными: повтор не изменит результат, поэтому попытка
    фиксируется как failed.

    Args:
        attempt_id: ID записи NotificationAttempt (создаётся оркестратором).
        to_email: Email получателя.
        task_name: Название задачи для текста письма.
        deadline: Дедлайн задачи (строка).
        is_late: True, если напоминание доставляется с опозданием (простоем
            сервера); в текст добавляется пометка «Пропущенное напоминание».
    """
    try:
        attempt = NotificationAttempt.objects.get(id=attempt_id)
    except NotificationAttempt.DoesNotExist:
        logger.error(f"❌ NotificationAttempt ID {attempt_id} не существует")
        return

    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", None) or getattr(
        settings, "EMAIL_HOST_USER", None
    )

    if not from_email:
        attempt.status = NotificationAttempt.STATUS_FAILED
        attempt.error_message = "DEFAULT_FROM_EMAIL / EMAIL_HOST_USER не настроены в settings.py"
        attempt.save(update_fields=["status", "error_message"])
        logger.error("❌ DEFAULT_FROM_EMAIL / EMAIL_HOST_USER не настроены в settings.py")
        return

    if is_late:
        subject = "Пропущенное напоминание о задаче — Daily Journal"
        header = "⚠️ Пропущенное напоминание! Время выполнить задачу:"
    else:
        subject = "Напоминание о задаче — Daily Journal"
        header = "⏰ Время выполнить задачу!"

    message = (
        f"{header}\n\n"
        f"Задача: {task_name}\n"
        f"Дедлайн: {deadline}"
    )

    logger.info(f"📬 Отправляем email: {task_name} → {to_email}")

    try:
        attempt.attempts += 1
        attempt.save(update_fields=["attempts"])

        send_mail(
            subject=subject,
            message=message,
            from_email=from_email,
            recipient_list=[to_email],
            fail_silently=False,
        )

    except (TimeoutError, ConnectionError, smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError) as e:
        attempt.status = NotificationAttempt.STATUS_FAILED
        attempt.error_message = f"Сетевая ошибка SMTP: {e}"
        attempt.save(update_fields=["status", "error_message"])

        logger.warning(
            f"⚠️ Сетевая ошибка email (попытка {attempt.attempts}/3): {e}"
        )
        countdown = self.default_retry_delay * (2 ** self.request.retries)
        raise self.retry(exc=e, countdown=countdown) from e

    except smtplib.SMTPAuthenticationError as e:
        # Неверный логин или пароль приложения — повторять бессмысленно
        attempt.status = NotificationAttempt.STATUS_FAILED
        attempt.error_message = f"Ошибка авторизации SMTP ({e.smtp_code}): {e.smtp_error}"
        attempt.save(update_fields=["status", "error_message"])

        logger.error(f"❌ Неустранимая ошибка авторизации SMTP: {e}")

    except smtplib.SMTPRecipientsRefused as e:
        attempt.status = NotificationAttempt.STATUS_FAILED
        attempt.error_message = f"Получатель отклонён SMTP: {e.recipients}"
        attempt.save(update_fields=["status", "error_message"])

        recipient_codes = [code for code, _ in e.recipients.values()]
        if recipient_codes and all(400 <= code < 500 for code in recipient_codes):
            logger.warning(
                f"⚠️ SMTP временно отклонил получателя "
                f"(попытка {attempt.attempts}/3): {e.recipients}"
            )
            countdown = self.default_retry_delay * (2 ** self.request.retries)
            raise self.retry(exc=e, countdown=countdown) from e

        logger.error(f"❌ Неустранимая ошибка SMTP: получатель отклонён: {e.recipients}")

    except smtplib.SMTPResponseException as e:
        attempt.status = NotificationAttempt.STATUS_FAILED
        attempt.error_message = f"SMTP вернул код {e.smtp_code}: {e.smtp_error}"
        attempt.save(update_fields=["status", "error_message"])

        # Коды 4xx (например, 421, 451) — временные сбои/лимиты, повторяем
        if 400 <= e.smtp_code < 500:
            logger.warning(
                f"⚠️ SMTP вернул временный код {e.smtp_code} "
                f"(попытка {attempt.attempts}/3). Перезапуск: {e}"
            )
            countdown = self.default_retry_delay * (2 ** self.request.retries)
            raise self.retry(exc=e, countdown=countdown) from e

        # Коды 5xx (несуществующий ящик, спам-блок и т.д.) — терминальные
        logger.error(
            f"❌ Неустранимая ошибка SMTP. Код {e.smtp_code}: {e}"
        )

    except smtplib.SMTPException as e:
        attempt.status = NotificationAttempt.STATUS_FAILED
        attempt.error_message = f"Ошибка SMTP: {e}"
        attempt.save(update_fields=["status", "error_message"])

        logger.error(f"❌ Неустранимая ошибка SMTP: {e}", exc_info=True)

    except Exception as e:
        attempt.status = NotificationAttempt.STATUS_FAILED
        attempt.error_message = f"Непредвиденная ошибка: {e}"
        attempt.save(update_fields=["status", "error_message"])

        logger.error(f"❌ Фатальная ошибка отправки email: {e}", exc_info=True)
        raise

    else:
        attempt.status = NotificationAttempt.STATUS_SENT
        attempt.sent_at = timezone.now()
        # Поле NOT NULL (blank=True без null=True): очищаем пустой строкой,
        # а не None, иначе PostgreSQL падает на IntegrityError и попытка
        # остаётся pending, хотя письмо уже доставлено.
        attempt.error_message = ""
        attempt.save(update_fields=["status", "sent_at", "error_message"])

        logger.info(f"✅ Email отправлен: {task_name} → {to_email}")


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def send_telegram_notification(self, attempt_id: int, chat_id: str,
                               task_name: str, deadline: str,
                               is_late: bool = False) -> None:
    """Асинхронная задача отправки Telegram-уведомления через Bot API.

    Загружает запись NotificationAttempt по ID, выполняет запрос к
    Telegram Bot API, фиксирует результат в БД.

    Повторяет попытку с экспоненциальной задержкой только при временных сбоях
    (сетевые ошибки, 429 и 5xx). Остальные коды считаются терминальными:
    например, 400 из-за неэкранированной разметки повтором не лечится.

    Args:
        attempt_id: ID записи NotificationAttempt (создаётся оркестратором).
        chat_id: ID чата получателя в Telegram.
        task_name: Название задачи для текста сообщения.
        deadline: Дедлайн задачи (строка).
        is_late: True, если напоминание доставляется с опозданием (простом
            сервера); в текст добавляется пометка «Пропущенное напоминание».
    """

    # БЛОК 1: Подготовка данных (без логики перезапусков)
    try:
        attempt = NotificationAttempt.objects.get(id=attempt_id)
    except NotificationAttempt.DoesNotExist:
        logger.error(f"❌ NotificationAttempt ID {attempt_id} не существует")
        return

    bot_token = settings.TELEGRAM_BOT_TOKEN
    if not bot_token:
        attempt.status = NotificationAttempt.STATUS_FAILED
        attempt.error_message = "TELEGRAM_BOT_TOKEN не задан в конфигурации Django"
        attempt.save(update_fields=["status", "error_message"])
        logger.error("❌ TELEGRAM_BOT_TOKEN не задан в конфигурации Django")
        return

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"

    # task_name приходит из пользовательского ввода. Без экранирования
    # символы < > & ломают разметку HTML, и Telegram отвечает 400
    # "can't parse entities", из-за чего уведомление не доставляется вовсе.
    header = (
        "⏰ <b>Пропущенное напоминание</b>"
        if is_late
        else "⏰ <b>Время выполнить задачу!</b>"
    )
    message_text = (
        f"{header}\n\n"
        f"💪 <b>Задача:</b> {html.escape(task_name)}\n"
        f"⏳ <b>Дедлайн:</b> {html.escape(deadline)}"
    )
    payload = {
        "chat_id": chat_id,
        "text": message_text,
        "parse_mode": "HTML",
    }

    logger.info(f"📬 Отправляем Telegram: {task_name} → {chat_id}")

    # БЛОК 2: Отправка и обработка исключений
    try:
        attempt.attempts += 1
        attempt.save(update_fields=["attempts"])

        response = requests.post(url, json=payload, timeout=REQUEST_TIMEOUT)

        if response.status_code != 200:
            raise NotificationError(
                message=f"Telegram API вернул HTTP {response.status_code}: {response.text}",
                details={
                    "status_code": response.status_code,
                    "response_text": response.text,
                },
            )

    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
        attempt.status = NotificationAttempt.STATUS_FAILED
        attempt.error_message = f"Сетевая ошибка: {e}"
        attempt.save(update_fields=["status", "error_message"])
        logger.warning(f"⚠️ Сетевая ошибка Telegram (попытка {attempt.attempts}/3): {e}")

        # Вычисляем задержку и вызываем ретрай
        countdown = self.default_retry_delay * (2 ** self.request.retries)
        raise self.retry(exc=e, countdown=countdown) from e

    except NotificationError as e:
        attempt.status = NotificationAttempt.STATUS_FAILED
        attempt.error_message = str(e)
        attempt.save(update_fields=["status", "error_message"])

        status_code = e.details.get("status_code")

        # Исправлено: добавлен список кодов [429, 500, 502, 503, 504]
        if status_code in RETRYABLE_STATUS_CODES:
            logger.warning(f"⚠️ Ошибка Telegram API (попытка {attempt.attempts}/3). Перезапуск... Ошибка: {e}")
            countdown = self.default_retry_delay * (2 ** self.request.retries)
            raise self.retry(exc=e, countdown=countdown) from e

        logger.error(f"❌ Фатальная ошибка Telegram API (повторы не требуются). HTTP {status_code}. Ошибка: {e}")

    except Exception as e:
        attempt.status = NotificationAttempt.STATUS_FAILED
        attempt.error_message = f"Непредвиденная ошибка: {e}"
        attempt.save(update_fields=["status", "error_message"])
        logger.error(f"❌ Фатальная ошибка отправки в Telegram: {e}", exc_info=True)
        raise

    else:
        # Успешный исход
        attempt.status = NotificationAttempt.STATUS_SENT
        attempt.sent_at = timezone.now()
        # Поле NOT NULL (blank=True без null=True): очищаем пустой строкой,
        # а не None, иначе PostgreSQL падает на IntegrityError и попытка
        # остаётся pending, хотя письмо уже доставлено.
        attempt.error_message = ""
        attempt.save(update_fields=["status", "sent_at", "error_message"])
        logger.info(f"✅ Telegram отправлен: {task_name} → {chat_id}")


def _rustore_message(task_name: str, deadline: str, is_late: bool, task_id: int | None) -> dict:
    """Формирует тело сообщения RuStore для напоминания о задаче."""
    title = (
        "Пропущенное напоминание — Daily Journal"
        if is_late
        else "Напоминание — Daily Journal"
    )
    header = "⚠️ Пропущенное напоминание!" if is_late else "⏰ Время выполнить задачу!"
    return {
        "notification": {
            "title": title,
            "body": f"{header}\n\nЗадача: {task_name}\nДедлайн: {deadline}",
        },
        "data": {
            "task_id": str(task_id) if task_id is not None else "",
            "type": "reminder",
            "deadline": deadline,
            "is_late": "1" if is_late else "0",
        },
        "android": {"ttl": getattr(settings, "RUSTORE_PUSH_TTL", "1h")},
    }


def _rustore_error(result: dict) -> str:
    """Достаёт статус и текст ошибки из ответа Topics API."""
    body = result.get("body") or {}
    error = body.get("error") if isinstance(body, dict) else {}
    status = ""
    message = ""
    if isinstance(error, dict):
        status = str(error.get("status", ""))
        message = str(error.get("message", ""))
    if not status and isinstance(body, dict):
        status = str(body.get("status", ""))
    if not message:
        message = str(result.get("text") or body.get("message") or "Неизвестная ошибка RuStore")
    return f"{status}: {message}" if status else message


def _chunks(items: list, size: int):
    """Разбивает список на пачки фиксированного размера."""
    for start in range(0, len(items), size):
        yield items[start:start + size]


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def subscribe_rustore_topic(self, device_id: int) -> None:
    """Подписывает токен устройства на топик его пользователя RuStore."""
    try:
        device = RustoreDevice.objects.get(id=device_id)
    except RustoreDevice.DoesNotExist:
        logger.error(f"❌ RustoreDevice ID {device_id} не существует")
        return

    topic = rustore_topics.topic_name(device.user_id)
    try:
        result = rustore_topics.subscribe(topic, [device.token])
    except RuntimeError as e:
        device.subscription_error = str(e)
        device.save(update_fields=["subscription_error"])
        logger.error(f"❌ {e}")
        return
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
        countdown = self.default_retry_delay * (2 ** self.request.retries)
        raise self.retry(exc=e, countdown=countdown) from e

    errors = (result.get("body") or {}).get("errors") or []
    if errors:
        device.is_active = False
        device.is_subscribed = False
        device.subscription_error = str(errors)
        device.save(update_fields=["is_active", "is_subscribed", "subscription_error"])
        logger.warning(f"⚠️ Push-токен {_mask_token(device.token)} деактивирован: {errors}")
        return

    if result["status_code"] == 200:
        device.is_subscribed = True
        device.subscription_error = ""
        device.synced_at = timezone.now()
        device.save(update_fields=["is_subscribed", "subscription_error", "synced_at"])
        logger.info(f"✅ Токен {_mask_token(device.token)} подписан на топик {topic}")
        return

    device.subscription_error = _rustore_error(result)
    device.save(update_fields=["subscription_error"])
    if result["status_code"] in RETRYABLE_STATUS_CODES:
        countdown = self.default_retry_delay * (2 ** self.request.retries)
        raise self.retry(exc=NotificationError(_rustore_error(result)), countdown=countdown)

    logger.error(f"❌ Не удалось подписать токен на топик {topic}: {device.subscription_error}")


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def unsubscribe_rustore_token(self, token: str, topic: str) -> None:
    """Отписывает push-токен от топика пользователя RuStore."""
    try:
        result = rustore_topics.unsubscribe(topic, [token])
    except RuntimeError as e:
        logger.error(f"❌ {e}")
        return
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
        countdown = self.default_retry_delay * (2 ** self.request.retries)
        raise self.retry(exc=e, countdown=countdown) from e

    if result["status_code"] == 200 and not (result.get("body") or {}).get("errors"):
        logger.info(f"✅ Токен {_mask_token(token)} отписан от топика {topic}")
        return

    logger.error(f"❌ Не удалось отписать токен {_mask_token(token)}: {_rustore_error(result)}")
    if result["status_code"] in RETRYABLE_STATUS_CODES:
        countdown = self.default_retry_delay * (2 ** self.request.retries)
        raise self.retry(exc=NotificationError(_rustore_error(result)), countdown=countdown)


@shared_task
def sync_rustore_subscriptions() -> str:
    """Ежедневно переподписывает активные токены и выявляет невалидные.

    Публикация в топик не возвращает ошибок по конкретным токенам, поэтому
    только повторная подписка позволяет узнать об устаревших токенах: RuStore
    отдаёт список ``errors`` в ответе ``batch_subscribe``. Операция идемпотентна.
    """
    if not getattr(settings, "RUSTORE_RECONCILE_ENABLED", True):
        return "Реконсиляция RuStore отключена"

    devices = list(
        RustoreDevice.objects.filter(is_active=True).values("id", "user_id", "token")
    )
    by_user: dict[int, list[dict]] = {}
    for device in devices:
        by_user.setdefault(device["user_id"], []).append(device)

    checked = 0
    deactivated = 0
    for user_id, user_devices in by_user.items():
        topic = rustore_topics.topic_name(user_id)
        for chunk in _chunks(user_devices, 100):
            tokens = [item["token"] for item in chunk]
            try:
                result = rustore_topics.subscribe(topic, tokens)
            except (RuntimeError, requests.exceptions.RequestException) as e:
                logger.error(f"❌ Реконсиляция топика {topic} не удалась: {e}")
                continue

            errors = (result.get("body") or {}).get("errors") or []
            bad_tokens = {
                str(item.get("push_token"))
                for item in errors
                if isinstance(item, dict) and item.get("push_token")
            }
            if bad_tokens:
                RustoreDevice.objects.filter(token__in=bad_tokens).update(
                    is_active=False,
                    is_subscribed=False,
                    subscription_error="Устаревший токен (batch_subscribe errors)",
                )
                deactivated += len(bad_tokens)

            good_ids = [
                item["id"] for item in chunk if item["token"] not in bad_tokens
            ]
            if good_ids and result["status_code"] == 200:
                RustoreDevice.objects.filter(id__in=good_ids).update(
                    is_subscribed=True,
                    subscription_error="",
                    synced_at=timezone.now(),
                )
                checked += len(good_ids)
            elif result["status_code"] != 200:
                logger.error(f"❌ Ошибка реконсиляции топика {topic}: {_rustore_error(result)}")

    return (
        f"Реконсиляция RuStore завершена: проверено {checked} токенов, "
        f"деактивировано {deactivated}"
    )


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def send_rustore_notification(
    self,
    attempt_id: int,
    topic: str,
    task_name: str,
    deadline: str,
    is_late: bool = False,
    task_id: int | None = None,
) -> None:
    """Публикует напоминание в топик пользователя RuStore.

    Один вызов на пользователя независимо от числа его устройств. Публикация
    не возвращает ошибок по отдельным токенам — невалидные токены выявляет
    ежедневная реконсиляция. Ретраям только временные ошибки (429/5xx/сеть);
    400/403 и отсутствие credentials считаем терминальными.

    Args:
        attempt_id: ID записи NotificationAttempt (создаётся оркестратором).
        topic: Имя топика пользователя RuStore.
        task_name: Название задачи для текста уведомления.
        deadline: Дедлайн задачи в локальном времени (строка).
        is_late: True, если напоминание доставляется с опозданием.
        task_id: ID задачи — кладётся в ``data`` для мобильного приложения.
    """
    try:
        attempt = NotificationAttempt.objects.get(id=attempt_id)
    except NotificationAttempt.DoesNotExist:
        logger.error(f"❌ NotificationAttempt ID {attempt_id} не существует")
        return

    attempt.attempts += 1
    attempt.save(update_fields=["attempts"])

    try:
        result = rustore_topics.publish(
            topic, _rustore_message(task_name, deadline, is_late, task_id)
        )
    except RuntimeError as e:
        attempt.status = NotificationAttempt.STATUS_FAILED
        attempt.error_message = str(e)
        attempt.save(update_fields=["status", "error_message"])
        logger.error(f"❌ {e}")
        return
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
        attempt.status = NotificationAttempt.STATUS_FAILED
        attempt.error_message = f"Сетевая ошибка RuStore Topics: {e}"
        attempt.save(update_fields=["status", "error_message"])
        countdown = self.default_retry_delay * (2 ** self.request.retries)
        raise self.retry(exc=e, countdown=countdown) from e

    if result["status_code"] == 200:
        attempt.status = NotificationAttempt.STATUS_SENT
        attempt.sent_at = timezone.now()
        attempt.error_message = ""
        attempt.save(update_fields=["status", "sent_at", "error_message"])
        logger.info(f"✅ RuStore Push опубликован в топик {topic}: {task_name}")
        return

    attempt.status = NotificationAttempt.STATUS_FAILED
    attempt.error_message = f"HTTP {result['status_code']}: {_rustore_error(result)}"
    attempt.save(update_fields=["status", "error_message"])

    if result["status_code"] in RETRYABLE_STATUS_CODES:
        countdown = self.default_retry_delay * (2 ** self.request.retries)
        raise self.retry(
            exc=NotificationError(attempt.error_message), countdown=countdown
        )

    logger.error(f"❌ Неустранимая ошибка публикации в топик {topic}: {attempt.error_message}")


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def send_rustore_notification_to_tokens(
    self,
    attempt_id: int,
    tokens: list[str],
    task_name: str,
    deadline: str,
    is_late: bool = False,
    task_id: int | None = None,
) -> None:
    """Резервная отправка напрямую по токенам (режим RUSTORE_DELIVERY_MODE=token).

    Оставляется для отката и smoke-проверок. Каждый токен получает отдельный
    POST; 400/404 деактивирует устройство, 429/5xx ретраятся.
    """
    try:
        attempt = NotificationAttempt.objects.get(id=attempt_id)
    except NotificationAttempt.DoesNotExist:
        logger.error(f"❌ NotificationAttempt ID {attempt_id} не существует")
        return

    project_id = settings.RUSTORE_PROJECT_ID
    service_token = settings.RUSTORE_SERVICE_TOKEN
    if not project_id or not service_token:
        attempt.status = NotificationAttempt.STATUS_FAILED
        attempt.error_message = (
            "RUSTORE_PROJECT_ID / RUSTORE_SERVICE_TOKEN не заданы в конфигурации Django"
        )
        attempt.save(update_fields=["status", "error_message"])
        logger.error(f"❌ {attempt.error_message}")
        return

    if not tokens:
        attempt.status = NotificationAttempt.STATUS_FAILED
        attempt.error_message = "Нет активных push-токенов RuStore для отправки"
        attempt.save(update_fields=["status", "error_message"])
        logger.error(f"❌ {attempt.error_message}")
        return

    url = RUSTORE_SEND_URL_TEMPLATE.format(project_id=project_id)
    headers = {
        "Authorization": f"Bearer {service_token}",
        "Content-Type": "application/json",
    }
    message = _rustore_message(task_name, deadline, is_late, task_id)

    logger.info(f"📬 Отправляем RuStore Push (токены): {task_name} → {len(tokens)} устройств(а)")

    attempt.attempts += 1
    attempt.save(update_fields=["attempts"])

    sent = 0
    errors: list[str] = []
    remaining: list[str] = []
    retry_exc: Exception | None = None

    for token in tokens:
        payload = {"message": {"token": token, **message}}
        masked = _mask_token(token)

        try:
            response = requests.post(url, json=payload, headers=headers, timeout=REQUEST_TIMEOUT)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
            errors.append(f"{masked}: сетевая ошибка: {e}")
            remaining.append(token)
            retry_exc = e
            continue

        if response.status_code == 200:
            sent += 1
            continue

        try:
            response_body = response.json()
        except ValueError:
            response_body = {}
        error = response_body.get("error", {}) if isinstance(response_body, dict) else {}
        error_status = error.get("status", "")
        error_text = error.get("message") or response.text
        errors.append(f"{masked}: HTTP {response.status_code} {error_status}: {error_text}")

        if response.status_code in (400, 404) or error_status in ("INVALID_ARGUMENT", "NOT_FOUND"):
            RustoreDevice.objects.filter(token=token).update(is_active=False)
            logger.warning(f"⚠️ Push-токен {masked} деактивирован: {error_status or response.status_code}")
        elif response.status_code in RETRYABLE_STATUS_CODES:
            retry_exc = NotificationError(
                message=f"RuStore Push вернул HTTP {response.status_code}: {error_text}",
                details={"status_code": response.status_code, "response_text": response.text},
            )
            remaining.append(token)

    if errors:
        attempt.status = NotificationAttempt.STATUS_FAILED
        attempt.error_message = "\n".join(errors)
    else:
        attempt.status = NotificationAttempt.STATUS_SENT
        attempt.sent_at = timezone.now()
        attempt.error_message = ""
    attempt.save(update_fields=["status", "sent_at", "error_message"])

    if retry_exc is not None:
        countdown = self.default_retry_delay * (2 ** self.request.retries)
        raise self.retry(
            exc=retry_exc,
            countdown=countdown,
            args=(attempt_id, remaining, task_name, deadline, is_late, task_id),
        ) from retry_exc

    if errors:
        logger.error(f"❌ RuStore Push (токены): доставлено {sent}/{len(tokens)}")
    else:
        logger.info(f"✅ RuStore Push (токены) отправлен: {task_name}")


@shared_task
def check_daily_reminders() -> str:
    """Периодическая задача Celery для проверки напоминаний и контроля просрочки.

    Функция вызывается планировщиком Celery Beat каждую минуту. Она инициализирует
    сервисный класс ReminderNotificationService, запускает конвейер обработки
    базовой таблицы задач и выводит итоговую статистику выполнения в логи Docker.

    Returns:
        str: Текстовый отчёт со статистикой для фиксации в Celery Result Backend.
    """
    logger.info("=== [Celery Beat] Запуск минутного планировщика напоминаний ===")

    try:
        from daily.services import ReminderNotificationService

        service = ReminderNotificationService()
        result = service.execute()

        report_message = (
            f"Обработка завершена успешно. "
            f"Отправлено: {result['sent']} шт. | "
            f"Просрочено: {result['overdue']} шт."
        )
        logger.info(f"=== [Celery Worker] {report_message} ===")
        return report_message

    except Exception as e:
        logger.error(
            f"❌ Критическая ошибка в планировщике Celery: {e!s}",
            exc_info=True,
        )
        raise
