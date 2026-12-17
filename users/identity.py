"""Локальная проверка удостоверений Identity Service.

Daily Journal доверяет удостоверениям устройств, проверяя подписи по вшитому
публичному root-ключу и опубликованному intermediate-документу. Сервис в момент
проверки не вызывается: intermediate и список отзывов кэшируются и обновляются
фоновой задачей, а проверка читает только локальный кэш.
"""

import base64
import json
import logging

import requests
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)

ISSUER_CACHE_KEY = "identity:issuer"
REVOCATIONS_CACHE_KEY = "identity:revocations"
TRUST_TTL = 3600
IDENTITY_REQUEST_TIMEOUT = 10


class InvalidIdentity(ValueError):
    """Удостоверение устройства не прошло проверку."""


def _decode_key(value: object) -> bytes:
    """Декодирует base64url-ключ в сырые 32 байта."""
    if not isinstance(value, str) or not value:
        raise InvalidIdentity("Публичный ключ отсутствует")
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (ValueError, TypeError) as exc:
        raise InvalidIdentity("Некорректный публичный ключ") from exc


def _canonical_bytes(document: dict) -> bytes:
    """Возвращает канонические байты документа без поля ``sig``."""
    payload = {key: value for key, value in document.items() if key != "sig"}
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _verify(document: dict, key: Ed25519PublicKey) -> None:
    """Проверяет подпись документа, поднимая InvalidIdentity при ошибке."""
    sig = document.get("sig")
    if not isinstance(sig, str):
        raise InvalidIdentity("Подпись документа отсутствует")
    try:
        key.verify(_decode_key(sig), _canonical_bytes(document))
    except (InvalidSignature, ValueError) as exc:
        raise InvalidIdentity("Неверная подпись документа") from exc


def _parse_timestamp(value: object, field: str) -> object:
    """Разбирает ISO 8601-время с обязательным часовым поясом."""
    if not isinstance(value, str) or not value.endswith("Z"):
        raise InvalidIdentity(f"Некорректный формат времени: {field}")
    try:
        parsed = timezone.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise InvalidIdentity(f"Некорректное время: {field}") from exc
    if parsed.tzinfo is None:
        raise InvalidIdentity(f"Время без часового пояса: {field}")
    return parsed


def get_issuer() -> dict:
    """Возвращает подписанный intermediate-документ из локального кэша.

    Если кэш пуст, используется подписанный документ из настроек — это
    позволяет работать в тестах и сразу после старта до первой фоновой загрузки.
    """
    issuer = cache.get(ISSUER_CACHE_KEY)
    if isinstance(issuer, dict):
        return issuer
    signature = getattr(settings, "IDENTITY_ISSUER_SIG", "")
    if not signature:
        raise InvalidIdentity("Intermediate-документ не загружен")
    return {
        "v": 1,
        "kid": settings.IDENTITY_ISSUER_KID,
        "pub_key": settings.IDENTITY_ISSUER_PUB_KEY,
        "issued_at": "2026-12-15T17:32:44Z",
        "expires_at": "2027-12-15T17:32:44Z",
        "sig": signature,
    }


def verify_identity(identity: object) -> Ed25519PublicKey:
    """Проверяет удостоверение устройства и возвращает его публичный ключ.

    Цепочка: вшитый root → кэшированный intermediate → удостоверение.
    Отзывы проверяются отдельно функцией :func:`is_revoked`.
    """
    if not isinstance(identity, dict):
        raise InvalidIdentity("Удостоверение не является объектом")
    if identity.get("v") != 1 or identity.get("kind") != "device_identity":
        raise InvalidIdentity("Неизвестный тип удостоверения")
    if _parse_timestamp(identity.get("expires_at"), "expires_at") <= timezone.now():
        raise InvalidIdentity("Удостоверение истекло")

    issuer = get_issuer()
    if identity.get("issuer_kid") != issuer.get("kid"):
        raise InvalidIdentity("Неизвестный issuer_kid")
    if _parse_timestamp(issuer.get("expires_at"), "issuer.expires_at") <= timezone.now():
        raise InvalidIdentity("Intermediate истёк")

    root = Ed25519PublicKey.from_public_bytes(_decode_key(settings.IDENTITY_ROOT_KEY))
    _verify(issuer, root)
    issuer_key = Ed25519PublicKey.from_public_bytes(_decode_key(issuer.get("pub_key")))
    _verify(identity, issuer_key)
    return Ed25519PublicKey.from_public_bytes(_decode_key(identity.get("pub_key")))


def is_revoked(device_id: str) -> bool:
    """Возвращает True, если устройство есть в кэше списка отзывов."""
    return device_id in (cache.get(REVOCATIONS_CACHE_KEY) or set())


def refresh_trust() -> tuple[int, int]:
    """Обновляет кэш intermediate и отзывов, возвращая их количество."""
    keys_url = getattr(settings, "IDENTITY_KEYS_URL", "").rstrip("/") + "/.well-known/identity/keys"
    issuer_count = 0
    try:
        response = requests.get(keys_url, timeout=IDENTITY_REQUEST_TIMEOUT)
        response.raise_for_status()
        issuer = response.json().get("issuer")
        if isinstance(issuer, dict):
            root = Ed25519PublicKey.from_public_bytes(_decode_key(settings.IDENTITY_ROOT_KEY))
            _verify(issuer, root)
            cache.set(ISSUER_CACHE_KEY, issuer, TRUST_TTL)
            issuer_count = 1
    except (requests.RequestException, ValueError, InvalidIdentity) as exc:
        logger.warning("Не удалось обновить intermediate: %s", exc)

    revoked_count = 0
    try:
        response = requests.get(
            settings.IDENTITY_REVOCATIONS_URL, timeout=IDENTITY_REQUEST_TIMEOUT
        )
        response.raise_for_status()
        document = response.json()
        revoked = document.get("revoked")
        if isinstance(revoked, list):
            issuer_key = Ed25519PublicKey.from_public_bytes(_decode_key(get_issuer().get("pub_key")))
            _verify(document, issuer_key)
            device_ids = {
                item["device_id"]
                for item in revoked
                if isinstance(item, dict) and isinstance(item.get("device_id"), str)
            }
            cache.set(REVOCATIONS_CACHE_KEY, device_ids, TRUST_TTL)
            revoked_count = len(device_ids)
    except (requests.RequestException, ValueError, InvalidIdentity) as exc:
        logger.warning("Не удалось обновить список отзывов: %s", exc)

    return issuer_count, revoked_count
