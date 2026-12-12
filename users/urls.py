"""
Маршрутизация (URL) приложения управления пользователями (users).

Включает в себя маршруты для стандартного веб-интерфейса (HTML-страницы)
и версионируемые эндпоинты REST API v1 (JSON).
"""

from django.contrib.auth import views as auth_views
from django.urls import path
from drf_spectacular.utils import OpenApiExample, extend_schema, extend_schema_view, inline_serializer
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularRedocView,
    SpectacularSwaggerView,
)
from rest_framework import serializers
from rest_framework_simplejwt.views import TokenBlacklistView, TokenRefreshView

from users.apps import UsersConfig
from users.forms import CustomSetPasswordForm
from users.views import (
    EmailConfirmationSentView,
    EmailConfirmView,
    PushChannelConfirmAPIView,
    PushChannelConnectAPIView,
    PushChannelDisconnectAPIView,
    PushChannelLinkView,
    PushChannelQRView,
    PushChannelStatusAPIView,
    ResendActivationView,
    UserMeAPIView,
    UserPasswordResetAPIView,
    UserPasswordResetConfirmAPIView,
    UserProfileUpdateView,
    UserRegisterAPIView,
    UserRegisterView,
    UserTokenObtainPairView,
    UserVerifyEmailAPIView,
    WebPasswordResetView,
)

# Пространство имен для URL-адресов приложения
app_name = UsersConfig.name

urlpatterns = [
    # =========================================================================
    # ВЕБ-ИНТЕРФЕЙС (HTML СТРАНИЦЫ ДЛЯ БРАУЗЕРА)
    # =========================================================================
    # Регистрация и подтверждение почты
    path("register/", UserRegisterView.as_view(), name="register"),
    path(
        "email-confirmation-sent/",
        EmailConfirmationSentView.as_view(),
        name="email_confirmation_sent",
    ),
    path(
        "email-confirm/<str:uidb64>/<str:token>/",
        EmailConfirmView.as_view(),
        name="email_confirm",
    ),
    # Повторная отправка ссылки активации, если письмо не дошло
    path(
        "resend-activation/",
        ResendActivationView.as_view(),
        name="resend_activation",
    ),
    # Вход и выход из системы (Сессии)
    path(
        "login/",
        auth_views.LoginView.as_view(template_name="users/login.html"),
        name="login",
    ),
    path(
        "logout/",
        auth_views.LogoutView.as_view(next_page="daily:task_list"),
        name="logout",
    ),
    # Полный цикл сброса пароля через сайт (Все 4 обязательных шага Django)
    path(
        "password-reset/",
        WebPasswordResetView.as_view(),
        name="password_reset",
    ),
    path(
        "password-reset/done/",
        auth_views.PasswordResetDoneView.as_view(
            template_name="users/password_reset_done.html"
        ),
        name="password_reset_done",
    ),
    path(
        "password-reset/confirm/<uidb64>/<token>/",
        auth_views.PasswordResetConfirmView.as_view(
            template_name="users/password_reset_confirm.html",
            success_url="/users/password-reset/complete/",
            form_class=CustomSetPasswordForm
        ),
        name="password_reset_confirm",
    ),
    path(
        "password-reset/complete/",
        auth_views.PasswordResetCompleteView.as_view(
            template_name="users/password_reset_complete.html"
        ),
        name="password_reset_complete",
    ),
    path(
        "profile/",
        UserProfileUpdateView.as_view(),
        name="profile"
    ),
    # QR-код подтверждения push-канала (только для авторизованного владельца)
    path(
        "push-channel/qr/",
        PushChannelQRView.as_view(),
        name="push_channel_qr",
    ),
    # Ссылка подключения: хранит тот же конверт, что и QR
    path(
        "push-channel/link/",
        PushChannelLinkView.as_view(),
        name="push_channel_link",
    ),
    # =========================================================================
    # REST API V1 (ДЛЯ МОБИЛЬНЫХ ПРИЛОЖЕНИЙ И ФРОНТЕНДА)
    # =========================================================================
    path(
        "api/v1/auth/login/", UserTokenObtainPairView.as_view(), name="api_token_obtain"
    ),
    path(
        "api/v1/auth/token/refresh/",
        extend_schema_view(
            post=extend_schema(
                summary="Обновление JWT-токена доступа (Access Token)",
                description="Принимает валидный `refresh` токен и возвращает новую пару токенов.",
                responses={
                    200: inline_serializer(
                        name="TokenRefreshResponse",
                        fields={"access": serializers.CharField(), "refresh": serializers.CharField(required=False)}
                    ),
                    401: inline_serializer(
                        name="TokenRefreshErrorResponse",
                        fields={"detail": serializers.CharField(default="Token is invalid or expired")}
                    )
                },
                tags=["Аутентификация"],
            )
        )(TokenRefreshView.as_view()),
        name="api_token_refresh",
    ),
    path(
        "api/v1/auth/logout/",
        extend_schema_view(
            post=extend_schema(
                summary="Выход из системы (Инвалидация токена)",
                description="Принимает `refresh` токен и заносит его в черный список базы данных.",
                responses={
                    200: inline_serializer(name="TokenBlacklistSuccessResponse", fields={}),
                    401: inline_serializer(
                        name="TokenBlacklistErrorResponse",
                        fields={"detail": serializers.CharField(default="Token is invalid or expired")}
                    )
                },
                examples=[OpenApiExample(name="Успешный выход", value={}, response_only=True, status_codes=["200"])],
                tags=["Аутентификация"],
            )
        )(TokenBlacklistView.as_view()),
        name="api_token_blacklist",
    ),
    path("api/v1/register/", UserRegisterAPIView.as_view(), name="api_register"),
    path("api/v1/email-verify/", UserVerifyEmailAPIView.as_view(), name="api_email_verify"),
    path("api/v1/me/", UserMeAPIView.as_view(), name="api_user_me"),
    path(
        "api/v1/push-channel/confirm/",
        PushChannelConfirmAPIView.as_view(),
        name="api_push_channel_confirm",
    ),
    path(
        "api/v1/push-channel/connect/",
        PushChannelConnectAPIView.as_view(),
        name="api_push_channel_connect",
    ),
    path(
        "api/v1/push-channel/status/",
        PushChannelStatusAPIView.as_view(),
        name="api_push_channel_status",
    ),
    path(
        "api/v1/push-channel/disconnect/",
        PushChannelDisconnectAPIView.as_view(),
        name="api_push_channel_disconnect",
    ),
    path("api/v1/password-reset/", UserPasswordResetAPIView.as_view(), name="api_password_reset"),
    path(
        "api/v1/password-reset/confirm/",
        UserPasswordResetConfirmAPIView.as_view(),
        name="api_password_reset_confirm",
    ),
    path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
    path("api/docs/", SpectacularSwaggerView.as_view(url_name="schema"), name="docs"),
    path("api/docs/redoc/", SpectacularRedocView.as_view(url_name="schema"), name="redoc"),
]


