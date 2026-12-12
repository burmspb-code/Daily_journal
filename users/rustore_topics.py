"""Вспомогательные функции для работы с RuStore Topics API.

Модуль не знает о моделях Django: он только формирует запросы к
``vkpns-topics.rustore.ru`` и возвращает статус вместе с разобранным телом
ответа. Все решения о деактивации токенов и ретраях принимают вызывающие
Celery-задачи из `daily.tasks`.
"""

import logging
from urllib.parse import quote

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

TOPIC_BASE_URL = "https://vkpns-topics.rustore.ru/v1/projects/{project_id}/topics/{topic}"
REQUEST_TIMEOUT = 15


def topic_name(user_id: int) -> str:
    """Возвращает детерминированное имя топика пользователя RuStore."""
    return f"user-{user_id}"


def _credentials() -> tuple[str, str]:
    """Возвращает project_id и ss_token либо выбрасывает понятную ошибку конфигурации."""
    project_id = settings.RUSTORE_PROJECT_ID
    service_token = settings.RUSTORE_SERVICE_TOKEN
    if not project_id or not service_token:
        raise RuntimeError(
            "RUSTORE_PROJECT_ID / RUSTORE_SERVICE_TOKEN не заданы в конфигурации Django"
        )
    return project_id, service_token


def _url(topic: str, action: str) -> str:
    """Формирует URL для действия batch_subscribe/batch_unsubscribe/publish."""
    project_id, _ = _credentials()
    base = TOPIC_BASE_URL.format(
        project_id=quote(str(project_id), safe=""),
        topic=quote(topic, safe=""),
    )
    return f"{base}/{action}"


def _post(topic: str, action: str, payload: dict) -> dict:
    """Выполняет POST в Topics API и возвращает статус и разобранное тело ответа."""
    _, service_token = _credentials()
    response = requests.post(
        _url(topic, action),
        json=payload,
        headers={
            "Authorization": f"Bearer {service_token}",
            "Content-Type": "application/json",
        },
        timeout=REQUEST_TIMEOUT,
    )
    try:
        body = response.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    return {
        "status_code": response.status_code,
        "body": body,
        "text": response.text,
    }


def subscribe(topic: str, tokens: list[str]) -> dict:
    """Подписывает пачку push-токенов на топик; ничего не делает для пустого списка."""
    if not tokens:
        return {"status_code": 200, "body": {"message": "no tokens"}, "text": ""}
    return _post(topic, "batch_subscribe", {"push_tokens": list(tokens)})


def unsubscribe(topic: str, tokens: list[str]) -> dict:
    """Отписывает пачку push-токенов от топика."""
    if not tokens:
        return {"status_code": 200, "body": {"message": "no tokens"}, "text": ""}
    return _post(topic, "batch_unsubscribe", {"push_tokens": list(tokens)})


def publish(topic: str, message: dict) -> dict:
    """Публикует сообщение в топик пользователя RuStore."""
    return _post(topic, "publish", {"message": message})
