"""Ограничения частоты запросов для публичных эндпоинтов приложения users."""

from rest_framework.throttling import SimpleRateThrottle


class PushChannelConfirmThrottle(SimpleRateThrottle):
    """Ограничивает подтверждение кода канала до 10 запросов в час на IP."""

    scope = "push_channel_confirm"
    rate = "10/hour"

    def get_cache_key(self, request, view):
        """Возвращает ключ счётчика, привязанный к IP клиента."""
        return self.cache_format % {
            "scope": self.scope,
            "ident": self.get_ident(request),
        }
