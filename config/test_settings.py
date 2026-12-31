"""Настройки Django для прогона автотестов.

Отдельный модуль нужен, чтобы тесты не зависели от локального PostgreSQL
и работали одинаково на машине разработчика и в CI: используется SQLite
в памяти, облегчённый хэшер паролей и синхронное выполнение Celery-задач.
"""

import base64
import os

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

# Значения по умолчанию задаются ДО импорта settings: в CI файла .env может
# не быть, а settings.py в неотладочном режиме требует явный SECRET_KEY.
os.environ.setdefault("SECRET_KEY", "test-only-secret-key")
os.environ.setdefault("DEBUG", "False")
os.environ.setdefault("ALLOWED_HOSTS", "testserver,localhost,127.0.0.1")

from .settings import *  # noqa: F403

DEBUG = False
ALLOWED_HOSTS = ["testserver", "localhost", "127.0.0.1"]

# Тестовый клиент ходит по http; без этого SecurityMiddleware редиректит
# все запросы на https и ломает проверки status_code в тестах.
SECURE_SSL_REDIRECT = False

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",
    }
}

# MD5 в разы быстрее PBKDF2: тесты не проверяют стойкость хэширования.
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

# Celery выполняет задачи синхронно, без подключения к Redis.
CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_EAGER_PROPAGATES = True

# Письма в тестах складываются в память и никуда не отправляются.
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"

# Тестовые значения для RuStore Push: реальные запросы в тестах мокются,
# но конфигурация должна быть валидной, чтобы задача отправки не падала
# на проверке настроек до мока HTTP-клиента.
RUSTORE_PROJECT_ID = "test-project"
RUSTORE_SERVICE_TOKEN = "test-service-token"  # noqa: S105 — тестовый мок, не секрет
RUSTORE_PUSH_TTL = "3600s"
PUSH_CHANNEL_BASE_URL = "https://194.58.223.7"

_TEST_KEY = Ed25519PrivateKey.generate()
PUSH_CHANNEL_SIGNING_KEY = base64.b64encode(
    _TEST_KEY.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
).decode("ascii")
PUSH_CHANNEL_KEY_ID = "test"
