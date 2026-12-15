class EmailActivationError(Exception):
    """Исключение для ошибок отправки письма активации."""
    pass


class InvalidActivationCode(Exception):
    """Исключение для невалидного или отозванного кода активации push-канала."""
    pass


class InvalidPushRequest(Exception):
    """Заявка подтверждения v4 неизвестна, истекла или уже использована."""
    pass


class InvalidIdentityProof(Exception):
    """Доказательство владения удостоверением устройства не прошло проверку."""
    pass


class PushRequestConflict(Exception):
    """Заявка уже подтверждена — повторный запрос должен получить 409."""
    pass
