"""Представления для регистрации, проверки подлинности и управления профилем пользователя."""

import base64
import logging
from typing import ClassVar

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth import views as auth_views
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.models import update_last_login
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.views.generic import CreateView, FormView, TemplateView, UpdateView, View
from drf_spectacular.utils import OpenApiResponse, extend_schema, extend_schema_view, inline_serializer
from rest_framework import serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.generics import CreateAPIView, RetrieveUpdateDestroyAPIView
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer
from rest_framework_simplejwt.views import TokenObtainPairView as SimpleJWTTokenObtainPairView

from .device_id import normalize_device_id
from .exceptions import DeviceIdRequired, InvalidActivationCode, PushChannelError
from .forms import CustomPasswordResetForm, CustomUserCreateForm, ResendActivationForm, UserProfileForm
from .models import CustomUser
from .push_channel import (
    SENDER_NAME,
    WAIT_SECONDS,
    channel_status,
    confirm_channel,
    decode_link_payload,
    disable_channel,
    generate_channel,
    link_payload_url,
    qr_payload,
    qr_png,
    signed_confirm_response,
    start_connection,
)
from .serializers import (
    EmailVerificationSerializer,
    PasswordResetConfirmSerializer,
    PasswordResetRequestSerializer,
    PushChannelConfirmSerializer,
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
from .throttles import PushChannelConfirmThrottle

User = get_user_model()

logger = logging.getLogger(__name__)


def render_push_connect_artifacts(request, user) -> str:
    """Возвращает HTML с QR-кодом и ссылкой для окна подключения."""
    return render_to_string(
        "users/partials/push_connect_artifacts.html",
        {
            "qr_url": reverse("users:push_channel_qr"),
            "share_url": link_payload_url(qr_payload(user)),
            "sender": SENDER_NAME,
        },
        request=request,
    )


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


class PushChannelQRView(LoginRequiredMixin, View):
    """Отдаёт авторизованному пользователю PNG с QR-кодом его push-канала."""

    def get(self, request, *_, **__):
        """Генерирует канал при первом запросе и возвращает QR без кэширования."""
        try:
            generate_channel(request.user)
            payload = qr_payload(request.user)
        except DeviceIdRequired as e:
            return JsonResponse(
                {"error": e.error_code, "detail": str(e)}, status=e.status
            )
        response = HttpResponse(qr_png(payload).getvalue(), content_type="image/png")
        response["Cache-Control"] = "no-store"
        return response


class PushChannelLinkView(View):
    """Показывает QR из ссылки подключения, открытой на телефоне."""

    def get(self, request, *_, **__):
        """Декодирует конверт из параметра `d` и рисует страницу с QR."""
        try:
            payload = decode_link_payload(request.GET.get("d", ""))
        except ValueError as e:
            raise Http404(str(e)) from e

        png = qr_png(payload).getvalue()
        image_uri = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        return render(
            request,
            "users/push_channel_link.html",
            {
                "qr_image_uri": image_uri,
                "sender": SENDER_NAME,
                "wait_seconds": WAIT_SECONDS,
                "share_url": link_payload_url(payload),
            },
        )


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
    summary="Подтверждение канала MobileGateway (v4)",
    description=(
        "Принимает подписанную заявку request_id и proof удостоверения устройства. "
        "Возвращает подписанный ответ с секретным топиком RuStore и sender. "
        "JWT не требуется: подлинность подтверждается удостоверением и proof."
    ),
    request=PushChannelConfirmSerializer,
    responses={
        200: inline_serializer(
            name="PushChannelConfirmSuccessResponse",
            fields={
                "v": serializers.IntegerField(),
                "provider": serializers.CharField(),
                "push_topic": serializers.CharField(),
                "sender": serializers.CharField(),
                "request_id": serializers.CharField(),
                "issued_at": serializers.CharField(),
                "sig": serializers.CharField(),
            },
        ),
        400: OpenApiResponse(description="Неизвестная или истёкшая заявка."),
        401: OpenApiResponse(description="Недействительное удостоверение или proof."),
        403: OpenApiResponse(description="Устройство отозвано."),
        409: OpenApiResponse(description="Заявка уже использована."),
        429: OpenApiResponse(description="Превышен лимит попыток подтверждения."),
    },
    tags=["Уведомления"],
)
class PushChannelConfirmAPIView(APIView):
    """API подтверждения заявки v4 для MobileGateway."""

    permission_classes = (AllowAny,)
    authentication_classes: ClassVar[tuple] = ()
    throttle_classes = (PushChannelConfirmThrottle,)
    serializer_class = PushChannelConfirmSerializer

    def post(self, request, *_, **__):
        """Проверяет proof и возвращает подписанный ответ с топиком."""
        serializer = PushChannelConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        proof = {
            key: data[key]
            for key in (
                "request_id",
                "device_id",
                "identity",
                "timestamp",
                "nonce",
                "sig",
            )
        }

        try:
            push_topic, _ = confirm_channel(data["request_id"], proof)
        except (PushChannelError, InvalidActivationCode) as e:
            error_code = getattr(e, "error_code", "invalid_code")
            return Response(
                {"error": error_code, "detail": str(e)},
                status=getattr(e, "status", status.HTTP_401_UNAUTHORIZED),
            )

        return Response(
            signed_confirm_response(data["request_id"], push_topic),
            status=status.HTTP_200_OK,
        )


@extend_schema(
    summary="Начать подключение push-канала",
    description=(
        "Если передан `trusted_device_id`, валидирует и сохраняет его в аккаунте, "
        "затем готовит секретный канал и возвращает доступные способы подключения: "
        "QR-код и ссылку. Окно ожидания в интерфейсе — 180 секунд."
    ),
    request=inline_serializer(
        name="PushChannelConnectRequest",
        fields={
            "trusted_device_id": serializers.CharField(required=False, allow_blank=True),
        },
    ),
    responses={
        200: inline_serializer(
            name="PushChannelConnectResponse",
            fields={
                "status": serializers.CharField(),
                "artifacts_html": serializers.CharField(),
                "wait_seconds": serializers.IntegerField(),
            },
        )
    },
    tags=["Уведомления"],
)
class PushChannelConnectAPIView(APIView):
    """API подготовки канала и получения способов подключения."""

    permission_classes = (IsAuthenticated,)
    # Веб-профиль ходит с сессионной кукой, мобильный клиент — с JWT.
    authentication_classes = (JWTAuthentication, SessionAuthentication)

    def post(self, request, *_, **__):
        """Сохраняет введённый device_id, затем создаёт или переиспользует канал."""
        device_id = request.data.get("trusted_device_id")
        if device_id is not None:
            try:
                normalized = normalize_device_id(device_id)
            except ValidationError as exc:
                return Response(
                    {"error": "invalid_device_id", "detail": exc.messages[0]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            request.user.trusted_device_id = normalized
            request.user.save(update_fields=["trusted_device_id"])

        try:
            start_connection(request.user)
        except DeviceIdRequired as e:
            return Response(
                {"error": e.error_code, "detail": str(e)}, status=e.status
            )
        return Response(
            {
                "status": channel_status(request.user),
                "artifacts_html": render_push_connect_artifacts(request, request.user),
                "wait_seconds": WAIT_SECONDS,
            },
            status=status.HTTP_200_OK,
        )


@extend_schema(
    summary="Состояние push-канала",
    description="Возвращает off, pending или connected для текущего пользователя.",
    responses={
        200: inline_serializer(
            name="PushChannelStatusResponse",
            fields={"status": serializers.CharField()},
        )
    },
    tags=["Уведомления"],
)
class PushChannelStatusAPIView(APIView):
    """API опроса состояния подключения из веб-профиля."""

    permission_classes = (IsAuthenticated,)
    authentication_classes = (JWTAuthentication, SessionAuthentication)

    def get(self, request, *_, **__):
        """Возвращает текущее состояние канала."""
        return Response(
            {"status": channel_status(request.user)}, status=status.HTTP_200_OK
        )


@extend_schema(
    summary="Отключить push-канал",
    description=(
        "Снимает флаг подключения, инвалидирует код и отправляет data-only "
        "channel_disabled в старый топик."
    ),
    request=None,
    responses={
        200: inline_serializer(
            name="PushChannelDisconnectResponse",
            fields={"status": serializers.CharField()},
        )
    },
    tags=["Уведомления"],
)
class PushChannelDisconnectAPIView(APIView):
    """API явного отключения push-канала пользователем."""

    permission_classes = (IsAuthenticated,)
    authentication_classes = (JWTAuthentication, SessionAuthentication)

    def post(self, request, *_, **__):
        """Отключает канал и возвращает новое состояние."""
        disable_channel(request.user)
        return Response(
            {"status": channel_status(request.user)}, status=status.HTTP_200_OK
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
