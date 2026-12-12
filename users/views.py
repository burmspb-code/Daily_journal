"""Представления для регистрации, проверки подлинности и управления профилем пользователя."""

import logging

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth import views as auth_views
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.models import update_last_login
from django.db import transaction
from django.http import HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.views.generic import CreateView, FormView, TemplateView, UpdateView, View
from drf_spectacular.utils import OpenApiResponse, extend_schema, extend_schema_view, inline_serializer
from rest_framework import serializers, status
from rest_framework.generics import CreateAPIView, RetrieveUpdateDestroyAPIView
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer
from rest_framework_simplejwt.views import TokenObtainPairView as SimpleJWTTokenObtainPairView

from .forms import CustomPasswordResetForm, CustomUserCreateForm, ResendActivationForm, UserProfileForm
from .models import CustomUser, RustoreDevice
from .serializers import (
    EmailVerificationSerializer,
    FCMTokenSerializer,
    PasswordResetConfirmSerializer,
    PasswordResetRequestSerializer,
    UserRegisterSerializer,
    UserSerializer,
)
from .services import (
    EmailActivationError,
    InvalidActivationToken,
    activate_user_by_token,
    register_inactive_user,
    resend_activation_email,
    send_password_reset_mail,
)

User = get_user_model()

logger = logging.getLogger(__name__)


# ========================= Представления для веб-интерфейса ===============================================


class UserRegisterView(CreateView):
    """Представление для регистрации пользователя на основе класса CreateView."""

    model = CustomUser
    form_class = CustomUserCreateForm
    template_name = "users/register.html"

    def get_success_url(self):
        return reverse("users:email_confirmation_sent")

    def get_context_data(self, **kwargs):
        """Добавляет класс is-invalid к полям с ошибками после валидации."""
        context = super().get_context_data(**kwargs)
        if "form" in kwargs and kwargs["form"].errors:
            kwargs["form"].add_is_invalid_class()
        return context

    def form_valid(self, form):
        """
        Регистрирует пользователя в статусе 'inactive' и отправляет письмо активации.
        """
        try:
            register_inactive_user(self.request, save_callback=form.save)
            return redirect(self.get_success_url())
        except EmailActivationError as e:
            messages.error(
                self.request,
                f"{e} Если вы уже регистрировались, попробуйте запросить повторную отправку ссылки активации.",
            )
            return self.render_to_response(self.get_context_data(form=form))


class EmailConfirmationSentView(TemplateView):
    """Страница с сообщением об отправке письма для подтверждения email."""

    template_name = "users/email_confirmation_sent.html"


class EmailConfirmView(View):
    """Веб-представление для активации аккаунта по ссылке из письма."""

    def get(self, request, uidb64, token):
        try:
            user = activate_user_by_token(uidb64, token)
        except InvalidActivationToken as e:
            messages.error(request, str(e))
            return redirect("users:login")

        messages.success(request, "Ваш аккаунт успешно активирован! Теперь вы можете войти.")
        return redirect(f"{reverse('users:login')}?email={user.email}")


class ResendActivationView(FormView):
    """Представление для повторной отправки письма активации."""

    template_name = "users/resend_activation.html"
    form_class = ResendActivationForm

    def get_success_url(self):
        return reverse("users:email_confirmation_sent")

    def form_valid(self, form):
        email = form.cleaned_data["email"]
        try:
            resend_activation_email(self.request, email)
        except EmailActivationError as e:
            # Сбой почтового сервиса не должен превращаться в 500: показываем
            # пользователю понятное сообщение и остаёмся на странице отправки.
            messages.error(
                self.request,
                f"{e} Попробуйте ещё раз через несколько минут.",
            )
            return self.render_to_response(self.get_context_data(form=form))
        return super().form_valid(form)


class UserProfileUpdateView(LoginRequiredMixin, UpdateView):
    """Представление для редактирования профиля в модальном окне.

    GET с заголовком ``X-Requested-With`` отдаёт только поля формы: их
    вставляет в модальное окно profile.js. Обычный GET перенаправляет на
    список задач, чтобы не показывать «голый» фрагмент как отдельную страницу.
    AJAX-POST отвечает JSON, обычный POST — редиректом.
    """

    model = CustomUser
    form_class = UserProfileForm
    template_name = "users/partials/profile_form.html"

    def get_success_url(self):
        return reverse("users:profile")

    def get_object(self, queryset=None):
        return self.request.user

    def get(self, request, *args, **kwargs):
        if request.headers.get("x-requested-with") != "XMLHttpRequest":
            return redirect("daily:task_list")
        return super().get(request, *args, **kwargs)

    def form_valid(self, form):
        self.object = form.save()
        if self.request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"success": True})
        messages.success(self.request, "Профиль успешно обновлен.")
        return HttpResponseRedirect(self.get_success_url())

    def form_invalid(self, form):
        if self.request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse(
                {"success": False, "errors": form.errors.get_json_data()},
                status=400,
            )
        return super().form_invalid(form)


class WebPasswordResetView(auth_views.PasswordResetView):
    """Кастомный PasswordResetView, использующий send_password_reset_mail."""

    template_name = "users/password_reset.html"
    form_class = CustomPasswordResetForm

    def get_success_url(self):
        return reverse("users:password_reset_done")

    def form_valid(self, form):
        email = form.cleaned_data["email"]
        logger.info(f"[PWD_RESET_WEB] Запрос на сброс пароля для email={email}")
        users = list(form.get_users(email))
        logger.info(f"[PWD_RESET_WEB] Найдено пользователей: {len(users)}")
        for user in users:
            try:
                logger.info(
                    "[PWD_RESET_WEB] Вызов send_password_reset_mail "
                    f"для user_id={user.pk}, email={user.email}, is_active={user.is_active}"
                )
                send_password_reset_mail(self.request, user)
                logger.info(f"[PWD_RESET_WEB] Успешно отправлено для user_id={user.pk}")
            except EmailActivationError:
                logger.exception(f"[PWD_RESET_WEB] EmailActivationError при отправке для user_id={user.pk}")
            except Exception:
                logger.exception(f"[PWD_RESET_WEB] Неожиданная ошибка при отправке для user_id={user.pk}")
        return HttpResponseRedirect(self.get_success_url())


# ========================= API-представления (DRF) ===============================================


@extend_schema_view(
    post=extend_schema(
        summary="Регистрация пользователя",
        description="Создает неактивного пользователя и отправляет письмо с ссылкой активации.",
        request=UserRegisterSerializer,
        responses={
            201: OpenApiResponse(description="Письмо с подтверждением отправлено."),
            400: OpenApiResponse(description="Ошибка валидации данных."),
        },
        tags=["Аутентификация"],
    )
)
class UserRegisterAPIView(CreateAPIView):
    """API-представление для регистрации нового пользователя."""

    permission_classes = (AllowAny,)
    serializer_class = UserRegisterSerializer

    def create(self, request, *_, **__):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            register_inactive_user(request, save_callback=serializer.save)
        except EmailActivationError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            {"detail": "Письмо с подтверждением отправлено на указанный email."},
            status=status.HTTP_201_CREATED,
        )


@extend_schema(
    summary="Подтверждение Email через API",
    description="Принимает uidb64 и token из письма в JSON и переводит аккаунт пользователя в статус 'активен'.",
    request=EmailVerificationSerializer,
    responses={
        200: inline_serializer(
            name="EmailVerificationSuccessResponse",
            fields={"detail": serializers.CharField(default="Аккаунт успешно активирован.")},
        ),
        400: inline_serializer(
            name="EmailVerificationFailedResponse",
            fields={"detail": serializers.CharField(default="Неверный или истекший токен.")},
        ),
    },
    tags=["Аутентификация"],
)
class UserVerifyEmailAPIView(APIView):
    """API-представление для подтверждения email пользователя по токену."""

    permission_classes = (AllowAny,)
    serializer_class = EmailVerificationSerializer

    def post(self, request, *_, **__):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            activate_user_by_token(
                uidb64=serializer.validated_data["uidb64"],
                token=serializer.validated_data["token"],
            )
        except InvalidActivationToken as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response({"detail": "Аккаунт успешно активирован."}, status=status.HTTP_200_OK)


class UserTokenObtainPairView(SimpleJWTTokenObtainPairView):
    """Кастомное представление для получения JWT-токенов."""

    permission_classes = (AllowAny,)
    serializer_class = TokenObtainPairSerializer

    def post(self, request, *_, **__):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        update_last_login(None, serializer.user)
        return Response(serializer.validated_data, status=status.HTTP_200_OK)


@extend_schema(
    summary="Получение и обновление профиля текущего пользователя",
    description=(
        "Возвращает данные текущего аутентифицированного пользователя. "
        "Поддерживает частичное обновление через PATCH."
    ),
    tags=["Профиль"],
)
class UserMeAPIView(RetrieveUpdateDestroyAPIView):
    """API для работы с профилем текущего пользователя."""

    permission_classes = (IsAuthenticated,)
    serializer_class = UserSerializer

    def get_object(self):
        return self.request.user

    def get_serializer_class(self):
        if self.request.method in ["PUT", "PATCH"]:
            return UserSerializer
        return UserSerializer


@extend_schema(
    summary="Регистрация и удаление push-токена RuStore",
    description=(
        "POST сохраняет push-токен устройства текущего пользователя: новый токен "
        "создаёт запись, повторный — обновляет владельца и флаг активности. "
        "DELETE деактивирует указанный токен текущего пользователя."
    ),
    request=FCMTokenSerializer,
    responses={
        200: OpenApiResponse(description="Токен обновлён или деактивирован."),
        201: OpenApiResponse(description="Токен зарегистрирован."),
        400: OpenApiResponse(description="Ошибка валидации данных."),
    },
    tags=["Уведомления"],
)
class FCMTokenAPIView(APIView):
    """API регистрации и деактивации push-токена RuStore для мобильного приложения."""

    permission_classes = (IsAuthenticated,)
    serializer_class = FCMTokenSerializer

    def post(self, request, *_, **__):
        """Создаёт или обновляет запись устройства для переданного push-токена."""
        serializer = FCMTokenSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        device, created = RustoreDevice.objects.update_or_create(
            token=serializer.validated_data["token"],
            defaults={"user": request.user, "is_active": True},
        )
        logger.info(f"📱 Push-токен {device.masked_token} зарегистрирован для user_id={request.user.id}")

        from daily.tasks import subscribe_rustore_topic
        from users.rustore_topics import topic_name

        transaction.on_commit(
            lambda: subscribe_rustore_topic.delay(device.id)
        )
        logger.info(f"📱 Подписка на топик {topic_name(request.user.id)} поставлена в очередь")

        return Response(
            {"detail": "Push-токен зарегистрирован.", "created": created},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    def delete(self, request, *_, **__):
        """Деактивирует токен, принадлежащий текущему пользователю."""
        serializer = FCMTokenSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        deactivated = RustoreDevice.objects.filter(
            token=serializer.validated_data["token"],
            user=request.user,
        ).update(is_active=False)
        logger.info(f"📱 Push-токен деактивирован: user_id={request.user.id}, count={deactivated}")

        if deactivated:
            from daily.tasks import unsubscribe_rustore_token
            from users.rustore_topics import topic_name

            token = serializer.validated_data["token"]
            topic = topic_name(request.user.id)
            transaction.on_commit(
                lambda: unsubscribe_rustore_token.delay(token, topic)
            )
            logger.info(f"📱 Отписка от топика {topic} поставлена в очередь")

        return Response(
            {"detail": "Push-токен деактивирован.", "deactivated": deactivated},
            status=status.HTTP_200_OK,
        )


@extend_schema(
    summary="Запрос на сброс пароля",
    description=(
        "Принимает email пользователя. Если аккаунт существует, "
        "отправляет письмо со ссылкой для сброса пароля."
    ),
    request=PasswordResetRequestSerializer,
    responses={
        200: inline_serializer(
            name="PasswordResetRequestResponse",
            fields={
                "detail": serializers.CharField(
                    default="Если этот адрес зарегистрирован в системе, на него отправлено письмо."
                )
            },
        ),
    },
    tags=["Аутентификация"],
)
class UserPasswordResetAPIView(APIView):
    """API-представление для запроса сброса пароля."""

    permission_classes = (AllowAny,)

    def post(self, request, *_, **__):
        serializer = PasswordResetRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"]

        try:
            user = User.objects.get(email=email)
            send_password_reset_mail(request, user)
        except User.DoesNotExist:
            pass
        except EmailActivationError:
            logger.exception("Ошибка отправки письма сброса пароля")
            pass

        return Response(
            {"detail": "Если этот адрес зарегистрирован в системе, на него отправлено письмо."},
            status=status.HTTP_200_OK,
        )


@extend_schema(exclude=True)
class UserPasswordResetConfirmAPIView(APIView):
    """API-представление для подтверждения сброса пароля по токену."""

    permission_classes = (AllowAny,)

    def post(self, request, *_, **__):
        serializer = PasswordResetConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user = serializer.context["user"]
        new_password = serializer.validated_data["new_password"]

        user.set_password(new_password)
        user.save()

        return Response(
            {"detail": "Пароль успешно изменён. Теперь вы можете войти."},
            status=status.HTTP_200_OK,
        )
