"""Активация секретного push-канала Daily Journal в приложении MobileGateway.

Конверт v4 не содержит секретов: QR и ссылка несут подписанную заявку с
коротким TTL и публичный сертификат провайдера. MobileGateway подтверждает
заявку удостоверением устройства, подписанным Identity Service, и получает
топик в подписанном ответе. Сервер не хранит push-токены устройств.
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
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from .device_id import normalize_device_id
from .exceptions import (
    DeviceIdRequired,
    ExpiredPushRequest,
    IdentityMismatch,
    InvalidIdentityProof,
    PushDeviceNotAllowed,
    PushRequestConflict,
    UnknownPushRequest,
)
from .identity import InvalidIdentity, is_revoked, verify_identity
from .models import CustomUser, IdentityNonce, PushChannelRequest

logger = logging.getLogger(__name__)

PROVIDER = "daily_journal"
SENDER_NAME = "Daily Journal"
TOPIC_PREFIX = "dj_"
QR_VERSION = 4
QR_ACTION = "push_channel_confirm"
CONTROL_TYPE_DISABLED = "channel_disabled"
CONFIRM_URL_NAME = "users:api_push_channel_confirm"
QR_URL_NAME = "users:push_channel_qr"
LINK_URL_NAME = "users:push_channel_link"
STATUS_URL_NAME = "users:api_push_channel_status"

# TTL заявки из спецификации v4; 180 секунд ожидания интерфейса заменены на него.
REQUEST_TTL_SECONDS = 170
WAIT_SECONDS = REQUEST_TTL_SECONDS
POLL_INTERVAL_MS = 2500
TIMESTAMP_WINDOW_SECONDS = 300

STATUS_OFF = "off"
STATUS_PENDING = "pending"
STATUS_CONNECTED = "connected"

LOG_TAIL_LENGTH = 6


def _signing_key() -> Ed25519PrivateKey:
    """Загружает приватный ключ провайдера из настроек Django."""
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
    """Подписывает конверт v4 приватным ключом провайдера."""
    signed = dict(envelope)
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


def _absolute_url(url_name: str) -> str:
    """Возвращает абсолютный HTTPS-адрес маршрута на базовом хосте."""
    base_url = (getattr(settings, "PUSH_CHANNEL_BASE_URL", "") or "").rstrip("/")
    if not base_url:
        raise RuntimeError("PUSH_CHANNEL_BASE_URL не задан в конфигурации Django")
    url = urljoin(f"{base_url}/", reverse(url_name).lstrip("/"))
    if not url.startswith("https://"):
        raise RuntimeError(f"адрес {url_name} должен использовать HTTPS")
    return url


def generate_channel(user: CustomUser) -> None:
    """Создаёт топик пользователя, если его ещё нет; идемпотентен."""
    if user.push_topic:
        return
    user.push_topic = _new_topic()
    user.save(update_fields=["push_topic"])
    logger.info("📱 Push-топик создан: topic=%s", mask_secret(user.push_topic))


def rotate_channel(user: CustomUser) -> None:
    """Ротирует топик: старые заявки и старый топик перестают работать."""
    user.push_topic = _new_topic()
    user.push_confirmed_at = None
    user.fcm_notifications = False
    user.save(update_fields=["push_topic", "push_confirmed_at", "fcm_notifications"])
    PushChannelRequest.objects.filter(user=user, used_at__isnull=True).delete()
    logger.info("🔄 Push-канал ротирован: topic=%s", mask_secret(user.push_topic))


def active_request(user: CustomUser) -> PushChannelRequest | None:
    """Возвращает живую неиспользованную заявку пользователя или None."""
    return (
        PushChannelRequest.objects.filter(
            user=user, used_at__isnull=True, expires_at__gt=timezone.now()
        )
        .order_by("-created_at")
        .first()
    )


def _require_trusted_device(user: CustomUser) -> str:
    """Проверяет, что в аккаунте указан корректный device_id."""
    try:
        return normalize_device_id(user.trusted_device_id)
    except ValidationError as exc:
        raise DeviceIdRequired("Сначала укажите device_id в настройках") from exc


def create_request(user: CustomUser) -> PushChannelRequest:
    """Создаёт заявку с TTL 170 секунд только при заполненном device_id."""
    _require_trusted_device(user)
    PushChannelRequest.objects.filter(expires_at__lte=timezone.now()).delete()
    return PushChannelRequest.objects.create(
        user=user,
        provider=PROVIDER,
        request_id=secrets.token_urlsafe(24),
        expires_at=timezone.now() + timedelta(seconds=REQUEST_TTL_SECONDS),
    )


def channel_status(user: CustomUser) -> str:
    """Возвращает состояние подключения: off, pending или connected."""
    if user.fcm_notifications and user.push_topic and user.push_confirmed_at:
        return STATUS_CONNECTED
    if user.push_topic and active_request(user):
        return STATUS_PENDING
    return STATUS_OFF


def start_connection(user: CustomUser) -> str:
    """Готовит канал и живую заявку для подключения, возвращая статус."""
    _require_trusted_device(user)
    status = channel_status(user)
    if status == STATUS_OFF and user.push_topic:
        rotate_channel(user)
    elif not user.push_topic:
        generate_channel(user)
    if not active_request(user):
        create_request(user)
    logger.info("📱 Подключение к push-каналу: status=%s", channel_status(user))
    return channel_status(user)


def _verify_proof(proof: dict, request: PushChannelRequest) -> tuple[Ed25519PublicKey, str]:
    """Проверяет proof устройства, возвращая его ключ и device_id."""
    if not isinstance(proof, dict):
        raise InvalidIdentityProof("Некорректное доказательство")
    timestamp = proof.get("timestamp")
    if not isinstance(timestamp, str) or not timestamp.endswith("Z"):
        raise InvalidIdentityProof("Некорректное время запроса")
    try:
        moment = timezone.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError as exc:
        raise InvalidIdentityProof("Некорректное время запроса") from exc
    if abs((timezone.now() - moment).total_seconds()) > TIMESTAMP_WINDOW_SECONDS:
        raise InvalidIdentityProof("Время запроса вне окна")

    try:
        device_key = verify_identity(proof.get("identity"))
    except InvalidIdentity as exc:
        raise InvalidIdentityProof(str(exc)) from exc

    device_id = proof.get("device_id")
    if not isinstance(device_id, str) or not device_id:
        raise InvalidIdentityProof("Не указан device_id")
    if is_revoked(device_id):
        raise InvalidIdentityProof("Устройство отозвано")

    signature = proof.get("sig")
    if not isinstance(signature, str):
        raise InvalidIdentityProof("Подпись запроса отсутствует")
    try:
        raw_sig = urlsafe_b64decode(signature + "=" * (-len(signature) % 4))
    except (ValueError, binascii.Error) as exc:
        raise InvalidIdentityProof("Неверная подпись запроса") from exc

    signed = {key: value for key, value in proof.items() if key != "sig"}
    if signed.get("request_id") is not None and signed["request_id"] != request.request_id:
        raise InvalidIdentityProof("request_id не совпадает с заявкой")
    variants = [signed]
    # Переходный режим: уже установленные APK подписывают proof без request_id.
    # Легаси-вариант принимается только если request_id в теле совпадает с
    # заявкой — иначе подменённый proof нельзя привязать к чужой заявке.
    if not getattr(settings, "PUSH_PROOF_REQUIRE_REQUEST_ID", False):
        if signed.get("request_id") == request.request_id:
            variants.append(
                {key: value for key, value in signed.items() if key != "request_id"}
            )

    verified = False
    for variant in variants:
        canonical = json.dumps(
            variant, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        try:
            device_key.verify(raw_sig, canonical)
            verified = True
            break
        except (InvalidSignature, ValueError):
            continue
    if not verified:
        raise InvalidIdentityProof("Неверная подпись запроса")

    nonce = proof.get("nonce")
    if not isinstance(nonce, str) or not nonce:
        raise InvalidIdentityProof("Не указан nonce")
    try:
        IdentityNonce.objects.create(nonce=nonce, device_id=device_id)
    except IntegrityError as exc:
        raise InvalidIdentityProof("Nonce уже использован") from exc
    return device_key, device_id


def confirm_channel(request_id: str, proof: dict) -> tuple[str, str]:
    """Подтверждает заявку v4 и возвращает топик с именем отправителя."""
    if not isinstance(request_id, str) or not request_id:
        raise UnknownPushRequest("Неизвестная заявка")
    request = (
        PushChannelRequest.objects.select_related("user")
        .filter(request_id=request_id, provider=PROVIDER)
        .first()
    )
    if request is None:
        raise UnknownPushRequest("Неизвестная заявка")
    if request.used_at is not None:
        raise PushRequestConflict("Заявка уже использована")
    if request.expires_at <= timezone.now():
        raise ExpiredPushRequest("Срок заявки истёк")

    _, device_id = _verify_proof(proof, request)

    identity = proof["identity"]
    if identity.get("device_id") != device_id:
        raise IdentityMismatch("Удостоверение выдано другому устройству")

    # Сверка с текущим значением поля аккаунта: если пользователь сменил
    # device_id после генерации QR, подтверждение отклоняется.
    user = request.user
    try:
        trusted_device_id = normalize_device_id(user.trusted_device_id)
    except ValidationError as exc:
        raise PushDeviceNotAllowed("Устройство не доверенное") from exc
    if device_id != trusted_device_id:
        raise PushDeviceNotAllowed("Устройство не доверенное")

    # Атомарно помечаем заявку использованной: гонка двух confirm даст 409.
    updated = PushChannelRequest.objects.filter(
        id=request.id, used_at__isnull=True
    ).update(used_at=timezone.now())
    if not updated:
        raise PushRequestConflict("Заявка уже использована")

    if not user.push_topic:
        generate_channel(user)
    if user.push_confirmed_at is None:
        user.push_confirmed_at = timezone.now()
    user.fcm_notifications = True
    user.save(update_fields=["push_confirmed_at", "fcm_notifications"])
    logger.info("📱 Push-канал подтверждён: topic=%s", mask_secret(user.push_topic))
    return user.push_topic, SENDER_NAME


def signed_confirm_response(request_id: str, push_topic: str) -> dict:
    """Возвращает подписанный ответ подтверждения для MobileGateway."""
    response = {
        "v": 1,
        "provider": PROVIDER,
        "push_topic": push_topic,
        "sender": SENDER_NAME,
        "request_id": request_id,
        "issued_at": timezone.now().isoformat().replace("+00:00", "Z"),
    }
    return _sign_envelope(response)


def disable_channel(user: CustomUser) -> None:
    """Отключает канал, инвалидирует заявки и ставит channel_disabled в очередь."""
    user.fcm_notifications = False
    user.push_confirmed_at = None
    user.save(update_fields=["fcm_notifications", "push_confirmed_at"])
    PushChannelRequest.objects.filter(user=user, used_at__isnull=True).delete()

    if not user.push_topic:
        return

    # Топик передаётся явно: до on_commit пользователь может включить галочку
    # и ротировать канал, поэтому читать его из БД в задаче нельзя.
    topic = user.push_topic
    from daily.tasks import send_push_channel_control

    transaction.on_commit(
        lambda: send_push_channel_control.delay(user.id, CONTROL_TYPE_DISABLED, topic)
    )
    logger.info("📱 Push-канал отключён: topic=%s", mask_secret(topic))


def apply_notifications_change(user: CustomUser, was_enabled: bool) -> None:
    """Синхронизирует канал после изменения галочки через API /me/."""
    if not was_enabled and user.fcm_notifications:
        start_connection(user)
    elif was_enabled and not user.fcm_notifications:
        disable_channel(user)


def qr_payload(user: CustomUser) -> dict:
    """Возвращает конверт v4 с подписанной заявкой для QR/ссылки."""
    request = active_request(user) or create_request(user)
    envelope = {
        "v": QR_VERSION,
        "action": QR_ACTION,
        "provider": PROVIDER,
        "endpoint": _absolute_url(CONFIRM_URL_NAME),
        "request_id": request.request_id,
        "expires_at": request.expires_at.isoformat().replace("+00:00", "Z"),
        "cert": dict(settings.PUSH_CHANNEL_CERT),
        "cert_sig": settings.PUSH_CHANNEL_CERT_SIG,
    }
    return _sign_envelope(envelope)


def _encoded_payload(payload: dict) -> str:
    """Возвращает конверт, закодированный в URL-safe base64."""
    data = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return urlsafe_b64encode(data.encode("utf-8")).decode("ascii").rstrip("=")


def link_payload_url(payload: dict) -> str:
    """Возвращает абсолютную ссылку подключения для отправки на телефон."""
    return f"{_absolute_url(LINK_URL_NAME)}?d={_encoded_payload(payload)}"


def decode_link_payload(encoded: str) -> dict:
    """Декодирует и проверяет конверт v4 из ссылки подключения."""
    try:
        raw = urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, TypeError, UnicodeDecodeError, binascii.Error) as exc:
        raise ValueError("Некорректная ссылка подключения") from exc

    if not isinstance(payload, dict):
        raise ValueError("Некорректная ссылка подключения")
    if payload.get("v") != QR_VERSION or payload.get("action") != QR_ACTION:
        raise ValueError("Неизвестная версия или действие ссылки")
    if payload.get("provider") != PROVIDER:
        raise ValueError("Неизвестный провайдер ссылки")
    cert = payload.get("cert")
    if not isinstance(cert, dict) or cert.get("provider") != PROVIDER:
        raise ValueError("Некорректный сертификат ссылки")
    endpoint = payload.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint.startswith("https://"):
        raise ValueError("Недоверенный адрес подтверждения")
    if not payload.get("request_id") or not payload.get("sig"):
        raise ValueError("Некорректная заявка ссылки")
    return payload


def connection_methods(user: CustomUser) -> list[dict]:
    """Возвращает способы подключения с адресами для веб-интерфейса."""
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
