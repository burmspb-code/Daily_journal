class EmailActivationError(Exception):
    """Исключение для ошибок отправки письма активации."""
    pass


class InvalidActivationCode(Exception):
    """Исключение для невалидного или отозванного кода активации push-канала."""
    pass
