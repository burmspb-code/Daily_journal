"""Нормализация идентификатора доверенного устройства.

MobileGateway генерирует ``dev_<32 hex>`` и подписывает его в удостоверении.
Daily Journal хранит то же значение, введённое пользователем, и сверяет его
при подтверждении push-канала.
"""

import re

from django.core.exceptions import ValidationError

DEVICE_ID_RE = re.compile(r"^dev_[0-9a-f]{32}$")


def normalize_device_id(value: str) -> str:
    """Приводит device_id к нижнему регистру и проверяет формат."""
    normalized = (value or "").strip().lower()
    if not DEVICE_ID_RE.fullmatch(normalized):
        raise ValidationError("device_id должен иметь вид dev_<32 hex-символа>")
    return normalized
