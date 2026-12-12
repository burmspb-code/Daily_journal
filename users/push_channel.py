"""Активация секретного push-канала Daily Journal в приложении MobileGateway.

Daily Journal не хранит push-токены устройств: он выдаёт пользователю секретный
топик RuStore и код активации, а мобильное приложение подписывается на топик
само после сканирования QR или перехода по ссылке. Модуль инкапсулирует
генерацию/ротацию канала, подтверждение кода, служебные сообщения, генерацию
QR-конверта и список доступных способов подключения.
"""

import binascii
import json
import logging
import secrets
from base64 import b64decode, urlsafe_b64decode, urlsafe_b64encode
from datetime import timedelta
from io import BytesIO
from urllib.parse import urljoin

import qrcode
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from django.conf import settings
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from .exceptions import InvalidActivationCode
from .models import CustomUser

logger = logging.getLogger(__name__)

# Стабильное имя отправителя: оно служит ключом канала в MobileGateway.
# Менять его нельзя без миграции и повторного подключения.
SENDER_NAME = "Daily Journal"
TOPIC_PREFIX = "dj_"
CODE_PREFIX = "djact_"
QR_VERSION = 1
QR_ACTION = "push_channel_confirm"
CONTROL_TYPE_DISABLED = "channel_disabled"
CONFIRM_URL_NAME = "users:api_push_channel_confirm"
QR_URL_NAME = "users:push_channel_qr"
LINK_URL_NAME = "users:push_channel_link"
STATUS_URL_NAME = "users:api_push_channel_status"

STATUS_OFF = "off"
STATUS_PENDING = "pending"
STATUS_CONNECTED = "connected"

# Окно ожидания относится только к интерфейсу: код остаётся многоразовым
# до ротации и не истекает через 180 секунд.
WAIT_SECONDS = 180
POLL_INTERVAL_MS = 2500

# Хвост секрета в логах: полные значения никогда не попадают в логи.
LOG_TAIL_LENGTH = 6


def _validate_sender() -> None:
    """Проверяет, что имя отправителя пригодно как ключ канала."""
    if not SENDER_NAME or len(SENDER_NAME) > 30:
        raise RuntimeError("SENDER_NAME должен быть непустой строкой длиной не более 30 символов")


_validate_sender()


def _signing_key() -> Ed25519PrivateKey:
    """Загружает приватный ключ подписи из настроек Django."""
    encoded = getattr(settings, "PUSH_CHANNEL_SIGNING_KEY", "")
    if not encoded:
        raise RuntimeError("PUSH_CHANNEL_SIGNING_KEY не задан")
    key = serialization.load_pem_private_key(b64decode(encoded), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise RuntimeError("PUSH_CHANNEL_SIGNING_KEY должен быть Ed25519")
    return key


def _canonical_envelope(envelope: dict) -> bytes:
    """Возвращает канонический JSON конверта без поля sig."""
    signed = {key: value for key, value in envelope.items() if key != "sig"}
    return json.dumps(
        signed, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _sign_envelope(envelope: dict) -> dict:
    """Добавляет kid и подпись Ed25519 в конверт QR/ссылки."""
    signed = dict(envelope)
    signed["kid"] = getattr(settings, "PUSH_CHANNEL_KEY_ID", "mg1")
    signature = _signing_key().sign(_canonical_envelope(signed))
    signed["sig"] = urlsafe_b64encode(signature).decode("ascii").rstrip("=")
    return signed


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


def _absolute_url(url_name: str) -> str:
    """Возвращает абсолютный HTTPS-адрес маршрута на базовом хосте."""
    base_url = (getattr(settings, "PUSH_CHANNEL_BASE_URL", "") or "").rstrip("/")
    if not base_url:
        raise RuntimeError("PUSH_CHANNEL_BASE_URL не задан в конфигурации Django")
    url = urljoin(f"{base_url}/", reverse(url_name).lstrip("/"))
    if not url.startswith("https://"):
        raise RuntimeError(f"адрес {url_name} должен использовать HTTPS")
    return url


def _confirm_endpoint() -> str:
    """Возвращает абсолютный HTTPS-адрес confirm-эндпоинта из конверта QR."""
    return _absolute_url(CONFIRM_URL_NAME)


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


def channel_status(user: CustomUser) -> str:
    """Возвращает состояние подключения: off, pending или connected."""
    if user.fcm_notifications and user.push_topic and user.push_confirmed_at:
        return STATUS_CONNECTED
    if user.push_topic and user.push_activation_code and not user.push_confirmed_at:
        return STATUS_PENDING
    return STATUS_OFF


def start_connection(user: CustomUser) -> str:
    """Готовит канал для подключения и возвращает его состояние.

    Уже подтверждённый канал не ротируется: один код можно сканировать на
    нескольких устройствах. После отключения код очищается, поэтому старый
    QR заменяется новым.
    """
    status = channel_status(user)
    if status == STATUS_OFF and user.push_topic:
        rotate_channel(user)
    elif not user.push_topic:
        generate_channel(user)
    logger.info("📱 Подключение к push-каналу: status=%s", channel_status(user))
    return channel_status(user)


def confirm_channel(code: str) -> tuple[str, str]:
    """Подтверждает код и возвращает топик с именем отправителя.

    Код многоразовый до ротации: повторное подтверждение просто возвращает
    тот же топик. Подтверждение приходит от MobileGateway и означает, что
    галочка выставляется приложением, а не пользователем вручную.
    """
    try:
        user = CustomUser.objects.get(push_activation_code=code)
    except CustomUser.DoesNotExist as exc:
        raise InvalidActivationCode("Неверный код активации.") from exc

    if not user.push_topic or not user.push_activation_code:
        raise InvalidActivationCode("Канал активации не найден.")

    if user.push_confirmed_at is None:
        user.push_confirmed_at = timezone.now()
        user.fcm_notifications = True
        user.save(update_fields=["push_confirmed_at", "fcm_notifications"])
    logger.info(
        "📱 Push-канал подтверждён приложением: topic=%s", mask_secret(user.push_topic)
    )
    return user.push_topic, SENDER_NAME


def rotate_channel(user: CustomUser) -> None:
    """Ротирует топик и код: старый QR и старый топик перестают работать."""
    user.push_topic = _new_topic()
    user.push_activation_code = _new_code()
    user.push_confirmed_at = None
    user.fcm_notifications = False
    user.save(
        update_fields=["push_topic", "push_activation_code", "push_confirmed_at", "fcm_notifications"]
    )
    logger.info(
        "🔄 Push-канал ротирован: topic=%s, code=%s",
        mask_secret(user.push_topic),
        mask_secret(user.push_activation_code),
    )


def disable_channel(user: CustomUser) -> None:
    """Отключает канал, инвалидирует код и ставит channel_disabled в очередь."""
    user.fcm_notifications = False
    user.push_activation_code = None
    user.push_confirmed_at = None
    user.save(update_fields=["fcm_notifications", "push_activation_code", "push_confirmed_at"])

    if not user.push_topic:
        return

    # Топик передаётся явно: до выполнения on_commit пользователь успеет
    # включить галочку и ротировать канал, поэтому читать его из БД в
    # задаче нельзя — сообщение ушло бы в новый канал.
    topic = user.push_topic
    from daily.tasks import send_push_channel_control

    transaction.on_commit(
        lambda: send_push_channel_control.delay(user.id, CONTROL_TYPE_DISABLED, topic)
    )
    logger.info("📱 Push-канал отключён: topic=%s", mask_secret(topic))


def apply_notifications_change(user: CustomUser, was_enabled: bool) -> None:
    """Синхронизирует канал после изменения галочки через API ``/me/``.

    Веб-форма больше не редактирует флаг: галочку выставляет MobileGateway
    через confirm, поэтому этот путь остаётся только для мобильного API.
    """
    if not was_enabled and user.fcm_notifications:
        start_connection(user)
    elif was_enabled and not user.fcm_notifications:
        disable_channel(user)


def qr_payload(user: CustomUser) -> dict:
    """Возвращает универсальный конверт QR-кода для подтверждения канала."""
    _validate_sender()
    if not user.push_topic or not user.push_activation_code:
        raise ValueError("Push-канал пользователя не создан")
    return _sign_envelope({
        "v": QR_VERSION,
        "action": QR_ACTION,
        "endpoint": _confirm_endpoint(),
        "payload": {
            "code": user.push_activation_code,
            # Код многоразовый до ротации; 180 секунд — только окно ожидания UI.
            "expires_at": None,
            "sender": SENDER_NAME,
            "wait_endpoint": _absolute_url(STATUS_URL_NAME),
            "wait_until": (timezone.now() + timedelta(seconds=WAIT_SECONDS)).isoformat(),
            "poll_interval_ms": POLL_INTERVAL_MS,
        },
    })


def _encoded_payload(payload: dict) -> str:
    """Возвращает конверт, закодированный в URL-safe base64."""
    data = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return urlsafe_b64encode(data.encode("utf-8")).decode("ascii").rstrip("=")


def link_payload_url(payload: dict) -> str:
    """Возвращает абсолютную ссылку подключения для отправки на телефон."""
    return f"{_absolute_url(LINK_URL_NAME)}?d={_encoded_payload(payload)}"


def decode_link_payload(encoded: str) -> dict:
    """Декодирует и проверяет конверт из ссылки подключения."""
    try:
        raw = urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, TypeError, UnicodeDecodeError, binascii.Error) as exc:
        raise ValueError("Некорректная ссылка подключения") from exc

    if not isinstance(payload, dict):
        raise ValueError("Некорректная ссылка подключения")
    if payload.get("v") != QR_VERSION:
        raise ValueError("Неизвестная версия формата ссылки")
    if payload.get("action") != QR_ACTION:
        raise ValueError("Неизвестное действие ссылки")

    inner = payload.get("payload")
    if not isinstance(inner, dict) or not inner.get("code") or inner.get("sender") != SENDER_NAME:
        raise ValueError("Некорректные параметры подключения")
    endpoint = payload.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint.startswith("https://"):
        raise ValueError("Недоверенный адрес подтверждения")
    return payload


def connection_methods(user: CustomUser) -> list[dict]:
    """Возвращает способы подключения с адресами для веб-интерфейса.

    Адреса относительные: браузер отправляет сессионную куку на тот же хост,
    на котором открыт профиль. Абсолютный адрес нужен только внутри конверта
    для приложения и в ссылке для отправки на телефон.
    """
    payload = qr_payload(user)
    return [
        {
            "id": "qr",
            "kind": "qr",
            "title": "QR-код",
            "link_label": "Открыть QR-код",
            "hint": "QR-код откроется в новом окне — отсканируйте его в MobileGateway.",
            "artifact_url": reverse(QR_URL_NAME),
        },
        {
            "id": "link",
            "kind": "link",
            "title": "Ссылка",
            "link_label": "Открыть ссылку",
            "hint": "Страница со ссылкой откроется в новом окне.",
            "artifact_url": f"{reverse(LINK_URL_NAME)}?d={_encoded_payload(payload)}",
        },
    ]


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
