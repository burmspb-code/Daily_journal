"""Исключения приложения users."""


class EmailActivationError(Exception):
    """Исключение для ошибок отправки письма активации."""

    pass


class InvalidActivationCode(Exception):
    """Исключение для невалидного или отозванного кода активации v3."""

    pass


class PushChannelError(Exception):
    """Базовое исключение протокола подтверждения push-канала v4."""

    status: int = 400
    error_code: str = "push_error"


class DeviceIdRequired(PushChannelError):
    """В аккаунте не указан device_id — QR не выдаётся."""

    status = 400
    error_code = "device_id_required"


class UnknownPushRequest(PushChannelError):
    """Заявка с таким request_id не найдена."""

    status = 404
    error_code = "unknown_request"


class ExpiredPushRequest(PushChannelError):
    """Срок жизни заявки истёк."""

    status = 400
    error_code = "expired"


class PushRequestConflict(PushChannelError):
    """Заявка уже использована, повторный confirm должен получить 409."""

    status = 409
    error_code = "already_used"


class InvalidIdentityProof(PushChannelError):
    """Доказательство владения удостоверением устройства не прошло проверку."""

    status = 401
    error_code = "invalid_proof"


class IdentityMismatch(PushChannelError):
    """Удостоверение выдано другому устройству."""

    status = 403
    error_code = "identity_mismatch"


class PushDeviceNotAllowed(PushChannelError):
    """Устройство не совпадает с доверенным device_id аккаунта."""

    status = 403
    error_code = "device_not_allowed"
