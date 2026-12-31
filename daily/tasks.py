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
from users import identity, rustore_topics
from users.models import CustomUser
from users.push_channel import CONTROL_TYPE_DISABLED, PROVIDER, mask_secret

logger = logging.getLogger(__name__)

# Единый таймаут для всех исходящих HTTP-запросов к внешним сервисам
REQUEST_TIMEOUT = 15

# Канал IMPORTANCE_HIGH в MobileGateway: RuStore SDK выбирает channelId
# из message.android.notification.channel_id (в message.notification поле
# не поддерживается и молча отбрасывается API).
RUSTORE_NOTIFICATION_CHANNEL_ID = "mg_notifications"
RUSTORE_DEFAULT_TTL = "3600s"


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def refresh_identity_trust(self) -> None:
    """Обновляет кэш intermediate и отзывов Identity Service.

    Проверка удостоверений в confirm/ локальная; эта задача только обновляет
    кэш, не участвуя в самом подтверждении канала.
    """
    issuer_count, revoked_count = identity.refresh_trust()
    logger.info(
        "🔑 Identity trust обновлён: intermediate=%s, отзывов=%s",
        issuer_count,
        revoked_count,
    )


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


def _rustore_message(
    topic: str, task_name: str, deadline: str, is_late: bool, task_id: int | None
) -> dict:
    """Формирует тело пуша-напоминания для публикации в топик пользователя.

    ``android.notification.channel_id`` направляет уведомление в канал
    ``mg_notifications`` MobileGateway (IMPORTANCE_HIGH, heads-up-баннер);
    Topics API требует в этой секции также ``title`` и ``body`` (иначе HTTP 400).
    ``android.ttl`` задаётся в формате duration (``3600s``).
    """
    title = (
        "Пропущенное напоминание — Daily Journal"
        if is_late
        else "Напоминание — Daily Journal"
    )
    header = "⚠️ Пропущенное напоминание!" if is_late else "⏰ Время выполнить задачу!"
    body = f"{header}\n\nЗадача: {task_name}\nДедлайн: {deadline}"
    return {
        "notification": {"title": title, "body": body},
        "data": {
            "topic": topic,
            "provider": PROVIDER,
            "type": "reminder",
            "task_id": str(task_id) if task_id is not None else "",
            "deadline": deadline,
            "is_late": "1" if is_late else "0",
        },
        "android": {
            "ttl": getattr(settings, "RUSTORE_PUSH_TTL", RUSTORE_DEFAULT_TTL),
            "notification": {
                "title": title,
                "body": body,
                "channel_id": RUSTORE_NOTIFICATION_CHANNEL_ID,
            },
        },
    }


def _rustore_control_message(control_type: str, topic: str) -> dict:
    """Формирует data-only служебное сообщение без секции notification."""
    return {
        "data": {
            "type": control_type,
            "v": "1",
            "topic": topic,
            "provider": PROVIDER,
        },
        "android": {"ttl": getattr(settings, "RUSTORE_PUSH_TTL", RUSTORE_DEFAULT_TTL)},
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


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def send_rustore_notification(
    self,
    attempt_id: int,
    push_topic: str,
    task_name: str,
    deadline: str,
    is_late: bool = False,
    task_id: int | None = None,
) -> None:
    """Публикует напоминание в секретный топик пользователя RuStore.

    Перед публикацией повторно проверяет флаг ``fcm_notifications``: если
    пользователь выключил канал, пока задача ждала в очереди, отправки не
    будет. Маршрутизация в MobileGateway идёт через ``data["topic"]``, так как
    Flutter-плагин не пробрасывает нативное поле ``from``. Ретраям только
    временные ошибки (429/5xx/сеть); 400/403 считаем терминальными.

    Args:
        attempt_id: ID записи NotificationAttempt (создаётся оркестратором).
        push_topic: Секретное имя топика пользователя.
        task_name: Название задачи для текста уведомления.
        deadline: Дедлайн задачи в локальном времени (строка).
        is_late: True, если напоминание доставляется с опозданием.
        task_id: ID задачи — кладётся в ``data`` для мобильного приложения.
    """
    try:
        attempt = NotificationAttempt.objects.select_related("task__owner").get(id=attempt_id)
    except NotificationAttempt.DoesNotExist:
        logger.error(f"❌ NotificationAttempt ID {attempt_id} не существует")
        return

    if not attempt.task.owner.fcm_notifications:
        attempt.status = NotificationAttempt.STATUS_FAILED
        attempt.error_message = "Канал RuStore отключён пользователем"
        attempt.save(update_fields=["status", "error_message"])
        logger.info(
            f"⏭️ Канал RuStore отключён пользователем, публикация в "
            f"топик {mask_secret(push_topic)} пропущена"
        )
        return

    attempt.attempts += 1
    attempt.save(update_fields=["attempts"])

    try:
        result = rustore_topics.publish(
            push_topic, _rustore_message(push_topic, task_name, deadline, is_late, task_id)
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
        logger.info(f"✅ RuStore Push опубликован в топик {mask_secret(push_topic)}: {task_name}")
        return

    attempt.status = NotificationAttempt.STATUS_FAILED
    attempt.error_message = f"HTTP {result['status_code']}: {_rustore_error(result)}"
    attempt.save(update_fields=["status", "error_message"])

    if result["status_code"] in RETRYABLE_STATUS_CODES:
        countdown = self.default_retry_delay * (2 ** self.request.retries)
        raise self.retry(
            exc=NotificationError(attempt.error_message), countdown=countdown
        )

    logger.error(
        f"❌ Неустранимая ошибка публикации в топик "
        f"{mask_secret(push_topic)}: {attempt.error_message}"
    )


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def send_push_channel_control(
    self, user_id: int, control_type: str, push_topic: str | None = None
) -> None:
    """Публикует data-only сообщение управления каналом без Attempt.

    ``push_topic`` передаётся явно из ``disable_channel``: к моменту выполнения
    ``on_commit`` пользователь может включить галочку и ротировать канал,
    поэтому читать текущий топик из БД было бы опасно.
    """
    if control_type != CONTROL_TYPE_DISABLED:
        logger.error(f"❌ Неизвестный тип управляющего сообщения: {control_type}")
        return

    if not push_topic:
        try:
            push_topic = CustomUser.objects.values_list("push_topic", flat=True).get(id=user_id)
        except CustomUser.DoesNotExist:
            logger.error(f"❌ Пользователь ID {user_id} не существует")
            return
    if not push_topic:
        logger.error(f"❌ У пользователя ID {user_id} нет топика для управляющего сообщения")
        return

    try:
        result = rustore_topics.publish(
            push_topic, _rustore_control_message(control_type, push_topic)
        )
    except RuntimeError as e:
        logger.error(f"❌ {e}")
        return
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
        countdown = self.default_retry_delay * (2 ** self.request.retries)
        raise self.retry(exc=e, countdown=countdown) from e

    if result["status_code"] == 200:
        logger.info(
            f"✅ Управляющее сообщение {control_type} опубликовано в "
            f"топик {mask_secret(push_topic)}"
        )
        return

    logger.error(
        f"❌ Не удалось опубликовать {control_type} в топик "
        f"{mask_secret(push_topic)}: {_rustore_error(result)}"
    )
    if result["status_code"] in RETRYABLE_STATUS_CODES:
        countdown = self.default_retry_delay * (2 ** self.request.retries)
        raise self.retry(
            exc=NotificationError(_rustore_error(result)), countdown=countdown
        )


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
