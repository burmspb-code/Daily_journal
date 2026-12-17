"""
Модуль моделей приложения управления пользователями (users).

Содержит кастомную модель пользователя CustomUser, расширяющую стандартный
функционал Django возможностью хранения номеров телефонов и аватаров.
Использует внешнюю библиотеку django-phonenumber-field для валидации номеров.

Применяется в качестве глобальной модели аутентификации проекта
через настройку AUTH_USER_MODEL в settings.py.
"""

from typing import ClassVar

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Index
from phonenumber_field.modelfields import PhoneNumberField

from .constants import TARIFF_LIMITS


def validate_telegram_id(value):
    """Дополнительная проверка: Telegram ID не может быть равен 0."""
    if value == 0:
        raise ValidationError("Telegram ID не может быть равен 0.")


class CustomUser(AbstractUser):
    """Кастомная модель пользователя."""

    username = models.CharField(max_length=100, unique=True, help_text="Введите ник")
    email = models.EmailField(
        unique=True, verbose_name="email", help_text="Введите адрес электронной почты"
    )
    phone_number = PhoneNumberField(
        blank=True,
        null=True,
        unique=True,
        verbose_name="Номер телефона",
        help_text="Введите номер телефона",
    )
    avatar = models.ImageField(
        null=True,
        blank=True,
        upload_to="avatars",
        verbose_name="Аватар",
        help_text="Загрузите аватар",
    )

    tg_chat_id = models.BigIntegerField(
        blank=True,
        null=True,
        verbose_name="ID Telegram",
        help_text="Введите ID чата Телеграм",
        validators=[
            # Ограничения по диапазону чисел для PostgreSQL BigIntegerField
            MinValueValidator(-9223372036854775808, message="Слишком маленькое или некорректное число."),
            MaxValueValidator(9223372036854775807, message="Введен слишком длинный ID."),
            # Кастомная функция, чтобы отсечь ноль
            validate_telegram_id
        ]
    )

    email_notifications = models.BooleanField(
        default=True,
        verbose_name="Уведомления по email",
        help_text="Получать уведомления по электронной почте"
    )

    telegram_notifications = models.BooleanField(
        default=False,
        verbose_name="Уведомления в Telegram",
        help_text="Получать уведомления в Telegram"
    )

    fcm_notifications = models.BooleanField(
        default=False,
        verbose_name="Push-уведомления (RuStore)",
        help_text="Получать пуш-уведомления в мобильном приложении через RuStore"
    )

    trusted_device_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        verbose_name="Доверенное устройство для push",
        help_text="device_id из MobileGateway (dev_<32 hex>); подтверждение принимается только от него",
    )

    # Секретный канал RuStore для MobileGateway. Имя топика не должно быть
    # угадываемым: доступ к чужим напоминаниям даёт знание push_topic,
    # поэтому в БД хранится случайное имя с префиксом приложения.
    push_topic = models.CharField(
        max_length=64,
        unique=True,
        null=True,
        blank=True,
        verbose_name="Топик push-канала",
        help_text="Секретное имя топика RuStore, известное только серверу и MobileGateway",
    )
    push_activation_code = models.CharField(
        max_length=64,
        unique=True,
        null=True,
        blank=True,
        verbose_name="Код активации push-канала",
        help_text="Секрет из QR-кода; многоразовый до ротации канала",
    )
    push_confirmed_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Время подтверждения push-канала",
        help_text="Когда MobileGateway подтвердил код и подписался на топик",
    )

    # Метка времени последней отправки ссылки активации. Служит для
    # ограничения частоты повторных отправок: пользователь не должен
    # спамить почтовым сервисом одним и тем же письмом.
    last_activation_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Последняя отправка ссылки активации",
        help_text="Время последней отправки ссылки активации",
    )

    # Счётчик отправок ссылки активации за текущие сутки. Обнуляется
    # плановой задачей либо лениво при проверке суточного лимита.
    activation_emails_sent_today = models.PositiveIntegerField(
        default=0,
        verbose_name="Отправок ссылки активации за сутки",
        help_text="Сколько раз письмо активации отправлялось за последние сутки",
    )

    USERNAME_FIELD = "username"  # Поле для входа (логин)
    REQUIRED_FIELDS: ClassVar[list[str]] = [
        "email"
    ]  # Что еще спросить при createsuperuser (кроме USERNAME_FIELD и пароля)

    class Meta:
        """Класс метаданных."""

        verbose_name = "пользователь"
        verbose_name_plural = "пользователи"

    def __str__(self):
        return f"{self.username} ({self.email})"


class PushChannelRequest(models.Model):
    """Одноразовая заявка на подключение push-канала (конверт v4).

    Заявка создаётся для авторизованного пользователя и живёт 170 секунд.
    ``request_id`` не содержит секрета: подлинность конверта обеспечивается
    подписью, а подлинность клиента — удостоверением устройства.
    """

    request_id = models.CharField(
        max_length=128,
        unique=True,
        verbose_name="Идентификатор заявки",
        help_text="Высокоэнтропийный одноразовый ID из конверта v4",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="push_channel_requests",
        verbose_name="Пользователь",
    )
    provider = models.CharField(
        max_length=64,
        default="daily_journal",
        verbose_name="Провайдер",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Создана")
    expires_at = models.DateTimeField(verbose_name="Истекает")
    used_at = models.DateTimeField(null=True, blank=True, verbose_name="Использована")

    class Meta:
        """Класс метаданных."""

        verbose_name = "заявка push-канала"
        verbose_name_plural = "заявки push-канала"
        indexes: ClassVar[list[Index]] = [Index(fields=["expires_at", "used_at"])]

    def __str__(self):
        return f"{self.provider}:{self.request_id[:12]}…"


class IdentityNonce(models.Model):
    """Одноразовый nonce запроса подтверждения (защита от replay)."""

    nonce = models.CharField(max_length=128, unique=True, verbose_name="Nonce")
    device_id = models.CharField(max_length=128, verbose_name="ID устройства")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Создан")

    class Meta:
        """Класс метаданных."""

        verbose_name = "nonce подтверждения"
        verbose_name_plural = "nonce подтверждений"

    def __str__(self):
        return f"{self.device_id}:{self.nonce[:8]}…"


class TariffPlans(models.Model):
    """Тарифные планы для пользователей."""

    class TariffNameChoices(models.TextChoices):
        BASE = "BASE", "Базовый"
        STANDARD = "STANDARD", "Стандартный"
        PREMIUM = "PREMIUM", "Премиум"

    plan_name = models.CharField(
        max_length=15,
        default=TariffNameChoices.BASE,
        choices=TariffNameChoices.choices,
        verbose_name="Тарифный план",
    )

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        blank=False,
        on_delete=models.CASCADE,
        related_name="tariff_plan",
        verbose_name="Пользователь",
    )

    expires_at = models.DateTimeField(
        blank=True,
        null=True,
        verbose_name="Дата окончания подписки",
    )

    max_tasks = models.PositiveIntegerField(
        blank=True,
        default=50,
        verbose_name="Макс. количество задач на ОДНУ закладку"
    )

    max_bookmarks = models.PositiveIntegerField(
        blank=True,
        default=5,
        verbose_name="Максимальное количество закладок"
    )

    is_archive = models.BooleanField(
        default=False,
        verbose_name="Флаг архивной подписки"
    )

    class Meta:
        """Класс метаданных."""

        verbose_name = "Тарифный план"
        verbose_name_plural = "Тарифные планы"

    def __str__(self):
        return f"{self.user.username} {self.get_plan_name_display()}"

    def save(self, *args, **kwargs):
        """Динамически задаем максимальные значения для задач и закладок."""

        tariff_limits = TARIFF_LIMITS.get(self.plan_name, TARIFF_LIMITS.get("BASE"))

        self.max_tasks = tariff_limits.get("MAX_TASKS", 50)
        self.max_bookmarks = tariff_limits.get("MAX_BOOKMARKS", 5)

        if self.user and self.user.is_superuser:
            self.max_tasks = 500
            self.max_bookmarks = 50

        super().save(*args, **kwargs)


