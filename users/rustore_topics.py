"""Вспомогательные функции публикации в RuStore Topics API.

Модуль не знает о моделях Django: он только формирует запрос к
``vkpns-topics.rustore.ru`` и возвращает статус вместе с разобранным телом
ответа. Подписками на топики занимается мобильное приложение MobileGateway,
поэтому серверу нужна только операция ``publish``.
"""

import logging
from urllib.parse import quote

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

TOPIC_BASE_URL = "https://vkpns-topics.rustore.ru/v1/projects/{project_id}/topics/{topic}"
REQUEST_TIMEOUT = 15


def _credentials() -> tuple[str, str]:
    """Возвращает project_id и S2S-токен либо ошибку конфигурации."""
    project_id = settings.RUSTORE_PROJECT_ID
    service_token = settings.RUSTORE_SERVICE_TOKEN
    if not project_id or not service_token:
        raise RuntimeError(
            "RUSTORE_PROJECT_ID / RUSTORE_SERVICE_TOKEN не заданы в конфигурации Django"
        )
    return project_id, service_token


def _url(topic: str) -> str:
    """Формирует URL публикации в топик RuStore."""
    project_id, _ = _credentials()
    base = TOPIC_BASE_URL.format(
        project_id=quote(str(project_id), safe=""),
        topic=quote(topic, safe=""),
    )
    return f"{base}/publish"


def _post(topic: str, payload: dict) -> dict:
    """Выполняет POST в Topics API и возвращает статус и тело ответа."""
    _, service_token = _credentials()
    response = requests.post(
        _url(topic),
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


def publish(topic: str, message: dict) -> dict:
    """Публикует сообщение в топик пользователя RuStore."""
    return _post(topic, {"message": message})
