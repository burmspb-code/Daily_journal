"""Активация секретного push-канала Daily Journal в приложении MobileGateway.

Daily Journal не хранит push-токены устройств: он выдаёт пользователю секретный
топик RuStore и код активации, а мобильное приложение подписывается на топик
само после сканирования QR. Модуль инкапсулирует генерацию/ротацию канала,
подтверждение кода, служебные сообщения и генерацию QR-конверта.
"""

import json
import logging
import secrets
from io import BytesIO
from urllib.parse import urljoin

import qrcode
from django.conf import settings
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from .exceptions import InvalidActivationCode
from .models import CustomUser

logger = logging.getLogger(__name__)

# Стабильное имя отправителя: оно служит ключом канала в MobileGateway.
# Менять его нельзя без миграции и повторного сканирования QR.
SENDER_NAME = "Daily Journal"
TOPIC_PREFIX = "dj_"
CODE_PREFIX = "djact_"
QR_VERSION = 1
QR_ACTION = "push_channel_confirm"
CONTROL_TYPE_DISABLED = "channel_disabled"
CONFIRM_URL_NAME = "users:api_push_channel_confirm"

# Хвост секрета в логах: полные значения никогда не попадают в логи.
LOG_TAIL_LENGTH = 6


def _validate_sender() -> None:
    """Проверяет, что имя отправителя пригодно как ключ канала."""
    if not SENDER_NAME or len(SENDER_NAME) > 30:
        raise RuntimeError("SENDER_NAME должен быть непустой строкой длиной не более 30 символов")


_validate_sender()


def mask_secret(value: str | None) -> str:
    """Возвращает только хвост секрета для безопасного логирования."""
    if not value:
        return "—"
    return f"...{value[-LOG_TAIL_LENGTH:]}"


def _new_topic() -> str:
    """Генерирует уникальное секретное имя топика с префиксом приложения."""
    return f"{TOPIC_PREFIX}{secrets.token_hex(16)}"


def _new_code() -> str:
    """Генерирует многоразовый до ротации код активации."""
    return f"{CODE_PREFIX}{secrets.token_urlsafe(24)}"


def generate_channel(user: CustomUser) -> None:
    """Создаёт канал пользователя, если его ещё нет; идемпотентен."""
    if user.push_topic:
        return
    user.push_topic = _new_topic()
    user.push_activation_code = _new_code()
    user.save(update_fields=["push_topic", "push_activation_code"])
    logger.info(
        "📱 Push-канал создан: topic=%s, code=%s",
        mask_secret(user.push_topic),
        mask_secret(user.push_activation_code),
    )


def confirm_channel(code: str) -> tuple[str, str]:
    """Подтверждает код и возвращает топик с именем отправителя.

    Код многоразовый до ротации: повторное подтверждение просто возвращает
    тот же топик и обновляет время первого подтверждения. Невалидный код,
    а также код отключённого канала, приводит к ``InvalidActivationCode``.
    """
    try:
        user = CustomUser.objects.get(push_activation_code=code)
    except CustomUser.DoesNotExist as exc:
        raise InvalidActivationCode("Неверный код активации.") from exc

    if not user.push_topic:
        raise InvalidActivationCode("Канал активации не найден.")
    if not user.fcm_notifications:
        raise InvalidActivationCode("Канал отключён пользователем.")

    if user.push_confirmed_at is None:
        user.push_confirmed_at = timezone.now()
        user.save(update_fields=["push_confirmed_at"])
    logger.info(
        "📱 Push-канал подтверждён: topic=%s", mask_secret(user.push_topic)
    )
    return user.push_topic, SENDER_NAME


def rotate_channel(user: CustomUser) -> None:
    """Ротирует топик и код: старый QR и старый топик перестают работать."""
    user.push_topic = _new_topic()
    user.push_activation_code = _new_code()
    user.push_confirmed_at = None
    user.save(update_fields=["push_topic", "push_activation_code", "push_confirmed_at"])
    logger.info(
        "🔄 Push-канал ротирован: topic=%s, code=%s",
        mask_secret(user.push_topic),
        mask_secret(user.push_activation_code),
    )


def disable_channel(user: CustomUser) -> None:
    """Выключает канал и ставит в очередь data-only ``channel_disabled``."""
    user.fcm_notifications = False
    user.save(update_fields=["fcm_notifications"])

    if not user.push_topic:
        return

    # Топик передаётся явно: до выполнения on_commit пользователь успеет
    # включить галочку и ротировать канал, поэтому читать его из БД в задаче
    # нельзя — служебное сообщение ушло бы в новый, ещё не отключённый канал.
    topic = user.push_topic
    from daily.tasks import send_push_channel_control

    transaction.on_commit(
        lambda: send_push_channel_control.delay(user.id, CONTROL_TYPE_DISABLED, topic)
    )
    logger.info("📱 Push-канал отключён: topic=%s", mask_secret(topic))


def apply_notifications_change(user: CustomUser, was_enabled: bool) -> None:
    """Синхронизирует канал после изменения галочки ``fcm_notifications``.

    Вызывается и веб-формой профиля, и API ``/me/``, чтобы не допустить двух
    расходящихся путей включения и отключения канала.
    """
    if not was_enabled and user.fcm_notifications:
        if user.push_topic:
            rotate_channel(user)
        else:
            generate_channel(user)
    elif was_enabled and not user.fcm_notifications:
        disable_channel(user)


def _confirm_endpoint() -> str:
    """Возвращает абсолютный HTTPS-адрес confirm-эндпоинта из конверта QR."""
    base_url = (getattr(settings, "PUSH_CHANNEL_BASE_URL", "") or "").rstrip("/")
    if not base_url:
        raise RuntimeError("PUSH_CHANNEL_BASE_URL не задан в конфигурации Django")
    endpoint = urljoin(
        f"{base_url}/", reverse(CONFIRM_URL_NAME).lstrip("/")
    )
    if not endpoint.startswith("https://"):
        raise RuntimeError("confirm-эндпоинт в QR должен использовать HTTPS")
    return endpoint


def qr_payload(user: CustomUser) -> dict:
    """Возвращает универсальный конверт QR-кода для подтверждения канала."""
    _validate_sender()
    if not user.push_topic or not user.push_activation_code:
        raise ValueError("Push-канал пользователя не создан")
    return {
        "v": QR_VERSION,
        "action": QR_ACTION,
        "endpoint": _confirm_endpoint(),
        "payload": {
            "code": user.push_activation_code,
            "expires_at": None,
            "sender": SENDER_NAME,
        },
    }


def qr_png(payload: dict) -> BytesIO:
    """Генерирует PNG с канонической JSON-сериализацией конверта."""
    data = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=4,
    )
    qr.add_data(data)
    qr.make(fit=True)
    image = qr.make_image(fill_color="black", back_color="white")
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    buffer.seek(0)
    return buffer
