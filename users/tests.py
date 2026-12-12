"""Тесты критичных сценариев приложения users.

Покрывают регистрацию, активацию по токену, ограничения повторной отправки
письма и расчёт лимитов тарифных планов.
"""

import json
from base64 import b64decode, urlsafe_b64decode
from datetime import timedelta
from unittest import mock

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.core import mail
from django.core.cache import cache
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework.test import APIClient

from users.constants import (
    ACTIVATION_RESEND_COOLDOWN_SECONDS,
    ACTIVATION_RESEND_DAILY_LIMIT,
    ACTIVATION_RESEND_WINDOW,
)
from users.exceptions import InvalidActivationCode
from users.models import CustomUser
from users.push_channel import (
    apply_notifications_change,
    channel_status,
    confirm_channel,
    decode_link_payload,
    disable_channel,
    generate_channel,
    link_payload_url,
    mask_secret,
    qr_payload,
    qr_png,
)
from users.services import (
    EmailActivationError,
    InvalidActivationToken,
    _can_resend_activation,
    activate_user_by_token,
    mark_activation_sent,
    register_inactive_user,
    resend_activation_email,
)

PASSWORD = "StrongPass-123"


def make_user(username="testuser", email="testuser@example.com", *, is_active=True):
    return CustomUser.objects.create_user(
        username=username, email=email, password=PASSWORD, is_active=is_active
    )


def activation_uid(user):
    return urlsafe_base64_encode(force_bytes(user.pk))


# =============================================================================
# РЕГИСТРАЦИЯ
# =============================================================================


@pytest.mark.django_db
@mock.patch("users.services.send_mail", return_value=1)
def test_register_inactive_user_saves_account_and_sends_activation(mock_send_mail):
    """Успешная регистрация: аккаунт создан неактивным, письмо отправлено."""
    request = RequestFactory().post("/users/register/")

    user = register_inactive_user(
        request,
        save_callback=lambda: make_user("newbie", "newbie@example.com", is_active=True),
    )

    assert user.is_active is False
    assert CustomUser.objects.filter(email="newbie@example.com").exists()

    mock_send_mail.assert_called_once()
    kwargs = mock_send_mail.call_args.kwargs
    assert kwargs["recipient_list"] == ["newbie@example.com"]
    assert "email-confirm" in kwargs["message"]
    assert kwargs["fail_silently"] is False


@pytest.mark.django_db
@mock.patch("users.services.send_mail", return_value=1)
def test_register_marks_activation_as_sent(_mock_send_mail):
    """После регистрации кулдаун повторной отправки уже действует."""
    request = RequestFactory().post("/users/register/")

    user = register_inactive_user(
        request,
        save_callback=lambda: make_user("sent", "sent@example.com"),
    )

    user.refresh_from_db()
    assert user.last_activation_sent_at is not None
    assert user.activation_emails_sent_today == 1
    assert _can_resend_activation(user) is False


@pytest.mark.django_db
@mock.patch(
    "users.services.send_mail",
    side_effect=OSError("Network is unreachable"),
)
def test_register_keeps_account_inactive_when_email_service_unavailable(_mock_send_mail):
    """Сбой почтового сервиса не удаляет аккаунт, не активирует его и не тратит лимит."""
    request = RequestFactory().post("/users/register/")

    with pytest.raises(EmailActivationError):
        register_inactive_user(
            request,
            save_callback=lambda: make_user("unlucky", "unlucky@example.com"),
        )

    created = CustomUser.objects.get(email="unlucky@example.com")
    assert created.is_active is False
    assert created.last_activation_sent_at is None
    assert created.activation_emails_sent_today == 0


@pytest.mark.django_db
@mock.patch("users.services.send_mail", return_value=0)
def test_register_raises_when_email_service_sends_nothing(_mock_send_mail):
    """Если бэкенд не принял ни одного письма, это считается ошибкой доставки."""
    request = RequestFactory().post("/users/register/")

    with pytest.raises(EmailActivationError):
        register_inactive_user(
            request,
            save_callback=lambda: make_user("another", "another@example.com"),
        )


@pytest.mark.django_db
@mock.patch("users.services.send_mail", return_value=1)
def test_register_view_creates_inactive_user(mock_send_mail, client):
    """Сквозной сценарий регистрации через веб-форму."""
    response = client.post(
        reverse("users:register"),
        {
            "username": "webuser",
            "email": "webuser@example.com",
            "phone_number": "",
            "tg_chat_id": "",
            "password1": PASSWORD,
            "password2": PASSWORD,
        },
        secure=True,
    )

    assert response.status_code == 302
    assert response.url == reverse("users:email_confirmation_sent")
    created = CustomUser.objects.get(username="webuser")
    assert created.is_active is False
    assert created.last_activation_sent_at is not None
    mock_send_mail.assert_called_once()


# =============================================================================
# АКТИВАЦИЯ ПО ТОКЕНУ
# =============================================================================


@pytest.mark.django_db
def test_activate_user_by_valid_token():
    """Валидный токен переводит аккаунт в активное состояние."""
    user = make_user(is_active=False)
    token = default_token_generator.make_token(user)

    activated = activate_user_by_token(activation_uid(user), token)

    assert activated.pk == user.pk
    activated.refresh_from_db()
    assert activated.is_active is True


@pytest.mark.django_db
def test_activate_user_with_invalid_token_raises():
    """Неверный токен не активирует аккаунт."""
    user = make_user(is_active=False)

    with pytest.raises(InvalidActivationToken) as exc_info:
        activate_user_by_token(activation_uid(user), "definitely-wrong-token")

    assert exc_info.value.reason == InvalidActivationToken.REASON_LINK_INVALID
    user.refresh_from_db()
    assert user.is_active is False


@pytest.mark.django_db
def test_activate_unknown_user_reports_missing_account():
    """Ссылка для несуществующего аккаунта даёт отдельную причину отказа."""
    unknown_uid = urlsafe_base64_encode(force_bytes(999_999))

    with pytest.raises(InvalidActivationToken) as exc_info:
        activate_user_by_token(unknown_uid, "any-token")

    assert exc_info.value.reason == InvalidActivationToken.REASON_ACCOUNT_MISSING


# =============================================================================
# ОГРАНИЧЕНИЯ ПОВТОРНОЙ ОТПРАВКИ
# =============================================================================


@pytest.mark.django_db
def test_resend_is_blocked_during_cooldown():
    user = make_user(is_active=False)
    user.last_activation_sent_at = timezone.now() - timedelta(
        seconds=ACTIVATION_RESEND_COOLDOWN_SECONDS - 1
    )
    user.activation_emails_sent_today = 1
    user.save(update_fields=["last_activation_sent_at", "activation_emails_sent_today"])

    assert _can_resend_activation(user) is False


@pytest.mark.django_db
def test_resend_is_blocked_by_daily_limit():
    user = make_user(is_active=False)
    user.last_activation_sent_at = timezone.now() - timedelta(
        seconds=ACTIVATION_RESEND_COOLDOWN_SECONDS + 1
    )
    user.activation_emails_sent_today = ACTIVATION_RESEND_DAILY_LIMIT
    user.save(update_fields=["last_activation_sent_at", "activation_emails_sent_today"])

    assert _can_resend_activation(user) is False


@pytest.mark.django_db
def test_resend_is_allowed_after_daily_window():
    """Через сутки после последней отправки лимит снова действует с нуля."""
    user = make_user(is_active=False)
    user.last_activation_sent_at = timezone.now() - ACTIVATION_RESEND_WINDOW - timedelta(seconds=1)
    user.activation_emails_sent_today = ACTIVATION_RESEND_DAILY_LIMIT
    user.save(update_fields=["last_activation_sent_at", "activation_emails_sent_today"])

    assert _can_resend_activation(user) is True


@pytest.mark.django_db
def test_mark_activation_sent_increments_counter_within_window():
    """Внутри суток счётчик растёт, а не сбрасывается."""
    user = make_user(is_active=False)
    user.last_activation_sent_at = timezone.now() - timedelta(hours=1)
    user.activation_emails_sent_today = 2
    user.save(update_fields=["last_activation_sent_at", "activation_emails_sent_today"])

    mark_activation_sent(user)

    user.refresh_from_db()
    assert user.activation_emails_sent_today == 3


@pytest.mark.django_db
def test_mark_activation_sent_resets_counter_after_daily_window():
    """Если прошло больше суток, счётчик начинается заново с единицы."""
    user = make_user(is_active=False)
    user.last_activation_sent_at = timezone.now() - ACTIVATION_RESEND_WINDOW - timedelta(minutes=1)
    user.activation_emails_sent_today = ACTIVATION_RESEND_DAILY_LIMIT
    user.save(update_fields=["last_activation_sent_at", "activation_emails_sent_today"])

    mark_activation_sent(user)

    user.refresh_from_db()
    assert user.activation_emails_sent_today == 1


@pytest.mark.django_db
@mock.patch("users.services.send_mail", return_value=1)
def test_resend_activation_starts_new_window_after_day(_mock_send_mail):
    """Ресенд после суток молчания снова разрешён и обнуляет счётчик."""
    user = make_user(is_active=False)
    user.last_activation_sent_at = timezone.now() - ACTIVATION_RESEND_WINDOW - timedelta(minutes=1)
    user.activation_emails_sent_today = ACTIVATION_RESEND_DAILY_LIMIT
    user.save(update_fields=["last_activation_sent_at", "activation_emails_sent_today"])
    request = RequestFactory().post("/users/resend-activation/")

    assert resend_activation_email(request, user.email) is True

    user.refresh_from_db()
    assert user.activation_emails_sent_today == 1
    assert user.last_activation_sent_at > timezone.now() - timedelta(seconds=5)


@pytest.mark.django_db
@mock.patch("users.services.send_mail", return_value=1)
def test_resend_activation_sends_mail_and_updates_counters(mock_send_mail):
    user = make_user(is_active=False)
    request = RequestFactory().post("/users/resend-activation/")

    assert resend_activation_email(request, user.email) is True

    user.refresh_from_db()
    assert user.last_activation_sent_at is not None
    assert user.activation_emails_sent_today == 1
    mock_send_mail.assert_called_once()
    assert mock_send_mail.call_args.kwargs["recipient_list"] == [user.email]


@pytest.mark.django_db
@mock.patch("users.services.send_mail", return_value=1)
def test_resend_activation_is_silent_for_unknown_and_active_accounts(mock_send_mail):
    """Ответ не раскрывает, существует ли адрес: письма просто не отправляются."""
    active_user = make_user(is_active=True)
    request = RequestFactory().post("/users/resend-activation/")

    assert resend_activation_email(request, "nobody@example.com") is False
    assert resend_activation_email(request, active_user.email) is False
    mock_send_mail.assert_not_called()


@pytest.mark.django_db
@mock.patch("users.services.send_mail", return_value=1)
def test_resend_view_redirects_on_success(mock_send_mail, client):
    """Успешная повторная отправка ведёт на страницу «письмо отправлено»."""
    user = make_user(is_active=False)

    response = client.post(
        reverse("users:resend_activation"),
        {"email": user.email},
        secure=True,
    )

    assert response.status_code == 302
    assert response.url == reverse("users:email_confirmation_sent")
    mock_send_mail.assert_called_once()


@pytest.mark.django_db
@mock.patch(
    "users.services.send_mail",
    side_effect=OSError("Network is unreachable"),
)
def test_resend_view_shows_error_instead_of_500_on_email_service_failure(
    _mock_send_mail, client
):
    """Сбой почтового сервиса при повторной отправке даёт ошибку, а не HTTP 500."""
    user = make_user(is_active=False)

    response = client.post(
        reverse("users:resend_activation"),
        {"email": user.email},
        secure=True,
    )

    assert response.status_code == 200
    assert response.context["form"].is_bound
    assert "Не удалось отправить письмо активации" in response.content.decode()

    user.refresh_from_db()
    assert user.last_activation_sent_at is None
    assert user.activation_emails_sent_today == 0


@pytest.mark.django_db
def test_resend_activation_uses_django_email_backend():
    """Письмо активации уходит через настроенный Django EmailBackend."""
    user = make_user(is_active=False)
    request = RequestFactory().post("/users/resend-activation/")

    assert resend_activation_email(request, user.email) is True

    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == [user.email]
    assert "email-confirm" in mail.outbox[0].body


# =============================================================================
# ТАРИФНЫЕ ПЛАНЫ
# =============================================================================


@pytest.mark.django_db
def test_new_user_gets_base_tariff_plan():
    user = make_user()

    plan = user.tariff_plan

    assert plan.plan_name == "BASE"
    assert plan.max_tasks == 50
    assert plan.max_bookmarks == 5


@pytest.mark.django_db
def test_tariff_plan_recalculates_limits_on_save():
    plan = make_user().tariff_plan

    plan.plan_name = "PREMIUM"
    plan.save()
    plan.refresh_from_db()

    assert plan.max_tasks == 250
    assert plan.max_bookmarks == 20


@pytest.mark.django_db
def test_superuser_gets_extended_limits():
    admin = CustomUser.objects.create_superuser(
        username="root", email="root@example.com", password=PASSWORD
    )

    plan = admin.tariff_plan

    assert plan.max_tasks == 500
    assert plan.max_bookmarks == 50


# =============================================================================
# ПРОФИЛЬ ПОЛЬЗОВАТЕЛЯ (МОДАЛЬНОЕ ОКНО)
# =============================================================================


@pytest.mark.django_db
def test_profile_modal_get_returns_only_form_fields(client):
    """AJAX-запрос отдаёт фрагмент формы, а не целую HTML-страницу."""
    client.force_login(make_user())

    response = client.get(
        reverse("users:profile"),
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        secure=True,
    )

    assert response.status_code == 200
    template_names = [template.name for template in response.templates]
    assert "users/partials/profile_form.html" in template_names
    assert b"<form" not in response.content
    assert b'id="id_phone_number"' in response.content


@pytest.mark.django_db
def test_profile_ajax_update_saves_and_returns_json(client):
    user = make_user()
    client.force_login(user)

    response = client.post(
        reverse("users:profile"),
        {"email_notifications": "on"},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        secure=True,
    )

    assert response.status_code == 200
    assert response.json() == {"success": True}

    user.refresh_from_db()
    assert user.email_notifications is True


@pytest.mark.django_db
def test_profile_ajax_invalid_update_returns_json_errors(client):
    client.force_login(make_user())

    response = client.post(
        reverse("users:profile"),
        {"tg_chat_id": "not-a-number"},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        secure=True,
    )

    assert response.status_code == 400
    data = response.json()
    assert data["success"] is False
    assert "tg_chat_id" in data["errors"]


@pytest.mark.django_db
def test_profile_page_without_ajax_redirects_to_tasks(client):
    """Прямой заход на /users/profile/ не должен показывать «голый» фрагмент."""
    client.force_login(make_user())

    response = client.get(reverse("users:profile"), secure=True)

    assert response.status_code == 302
    assert response.url == reverse("daily:task_list")


# =============================================================================
# QR-АКТИВАЦИЯ PUSH-КАНАЛА (MOBILEGATEWAY)
# =============================================================================


def api_client_for(user):
    """Возвращает DRF-клиент, авторизованный как переданный пользователь."""
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def enable_push(user):
    """Включает галочку пушей и создаёт секретный канал пользователя."""
    user.fcm_notifications = True
    user.save(update_fields=["fcm_notifications"])
    generate_channel(user)
    return user


@pytest.mark.django_db
def test_generate_channel_is_idempotent():
    """Повторная генерация не меняет уже выданные топик и код."""
    user = make_user("channel-owner", "channel-owner@example.com")

    generate_channel(user)
    topic, code = user.push_topic, user.push_activation_code
    generate_channel(user)
    user.refresh_from_db()

    assert topic.startswith("dj_")
    assert code.startswith("djact_")
    assert user.push_topic == topic
    assert user.push_activation_code == code
    assert "..." in mask_secret(topic)
    assert topic[-6:] in mask_secret(topic)


@pytest.mark.django_db
def test_confirm_channel_returns_topic_and_sender():
    """Подтверждение возвращает топик и sender; код многоразовый."""
    user = enable_push(make_user("confirmer", "confirmer@example.com"))

    topic, sender = confirm_channel(user.push_activation_code)
    assert topic == user.push_topic
    assert sender == "Daily Journal"
    user.refresh_from_db()
    assert user.push_confirmed_at is not None

    first_confirmed_at = user.push_confirmed_at
    assert confirm_channel(user.push_activation_code) == (topic, sender)
    user.refresh_from_db()
    assert user.push_confirmed_at == first_confirmed_at


@pytest.mark.django_db
def test_confirm_channel_rejects_unknown_and_disabled_code():
    """Неизвестный код и код отключённого канала не подтверждаются."""
    with pytest.raises(InvalidActivationCode):
        confirm_channel("djact_unknown")

    user = make_user("disabled-channel", "disabled-channel@example.com")
    generate_channel(user)
    old_code = user.push_activation_code
    with mock.patch("daily.tasks.send_push_channel_control"):
        disable_channel(user)
    with pytest.raises(InvalidActivationCode):
        confirm_channel(old_code)


@pytest.mark.django_db
def test_confirm_channel_sets_flag_from_application():
    """Подтверждение от приложения само включает галочку и публикацию."""
    user = make_user("app-connect", "app-connect@example.com")
    generate_channel(user)
    assert user.fcm_notifications is False
    assert channel_status(user) == "pending"

    topic, sender = confirm_channel(user.push_activation_code)

    user.refresh_from_db()
    assert topic == user.push_topic
    assert sender == "Daily Journal"
    assert user.fcm_notifications is True
    assert user.push_confirmed_at is not None
    assert channel_status(user) == "connected"


@pytest.mark.django_db
def test_confirm_endpoint_returns_topic_and_sender_without_jwt():
    """Публичный confirm по коду возвращает топик и sender без авторизации."""
    user = enable_push(make_user("confirm-api", "confirm-api@example.com"))

    response = APIClient().post(
        reverse("users:api_push_channel_confirm"),
        {"code": user.push_activation_code},
        format="json",
    )

    assert response.status_code == 200
    assert response.json() == {
        "detail": "Канал подтверждён.",
        "push_topic": user.push_topic,
        "sender": "Daily Journal",
    }


@pytest.mark.django_db
def test_confirm_endpoint_rejects_invalid_code():
    """Неверный код даёт 400 без утечки топика."""
    response = APIClient().post(
        reverse("users:api_push_channel_confirm"), {"code": "bad"}, format="json"
    )

    assert response.status_code == 400
    assert "push_topic" not in response.json()


@pytest.mark.django_db
def test_confirm_endpoint_is_throttled():
    """После десяти попыток с одного IP confirm отвечает 429."""
    user = enable_push(make_user("throttled", "throttled@example.com"))
    cache.clear()
    url = reverse("users:api_push_channel_confirm")

    for _ in range(10):
        response = APIClient().post(
            url, {"code": user.push_activation_code}, format="json", REMOTE_ADDR="10.9.8.7"
        )
        assert response.status_code == 200

    response = APIClient().post(
        url, {"code": user.push_activation_code}, format="json", REMOTE_ADDR="10.9.8.7"
    )
    assert response.status_code == 429
    cache.clear()


@pytest.mark.django_db
def test_qr_payload_and_png():
    """QR несёт конверт с кодом и sender, но не содержит топик."""
    user = enable_push(make_user("qr-owner", "qr-owner@example.com"))

    payload = qr_payload(user)

    assert payload["v"] == 1
    assert payload["action"] == "push_channel_confirm"
    assert payload["endpoint"] == "https://194.58.223.7/users/api/v1/push-channel/confirm/"
    assert payload["payload"]["code"] == user.push_activation_code
    assert payload["payload"]["sender"] == "Daily Journal"
    assert payload["payload"]["expires_at"] is None
    assert payload["payload"]["wait_endpoint"] == (
        "https://194.58.223.7/users/api/v1/push-channel/status/"
    )
    assert payload["payload"]["poll_interval_ms"] == 2500
    assert "wait_until" in payload["payload"]
    assert payload["kid"] == "test"
    assert payload["sig"]
    assert user.push_topic not in json.dumps(payload)
    assert qr_png(payload).getvalue().startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.django_db
def test_qr_envelope_signature_is_verifiable():
    """Подпись Ed25519 проверяется и ломается при изменении конверта."""
    user = enable_push(make_user("sign-owner", "sign-owner@example.com"))
    payload = qr_payload(user)
    signature = urlsafe_b64decode(payload["sig"] + "=" * (-len(payload["sig"]) % 4))

    key = serialization.load_pem_private_key(
        b64decode(settings.PUSH_CHANNEL_SIGNING_KEY), password=None
    )
    canonical = json.dumps(
        {key: value for key, value in payload.items() if key != "sig"},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    key.public_key().verify(signature, canonical)

    changed = dict(payload)
    changed["action"] = "other_action"
    changed_canonical = json.dumps(
        {key: value for key, value in changed.items() if key != "sig"},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    with pytest.raises(InvalidSignature):
        key.public_key().verify(signature, changed_canonical)


@pytest.mark.django_db
def test_qr_view_requires_login_and_works_before_connection(client):
    """QR доступен владельцу ещё до подтверждения и не кэшируется."""
    url = reverse("users:push_channel_qr")
    user = make_user("qr-view", "qr-view@example.com")

    assert client.get(url).status_code in (302, 403)

    client.force_login(user)
    response = client.get(url)

    assert response.status_code == 200
    assert response["Content-Type"] == "image/png"
    assert response["Cache-Control"] == "no-store"
    user.refresh_from_db()
    assert user.push_topic is not None
    assert channel_status(user) == "pending"


@pytest.mark.django_db
def test_connect_endpoint_accepts_session_authentication(client):
    """Браузер с сессионной кукой может начать подключение."""
    user = make_user("session-connect", "session-connect@example.com")
    client.force_login(user)

    response = client.post(reverse("users:api_push_channel_connect"))

    assert response.status_code == 200
    assert response.json()["status"] == "pending"


@pytest.mark.django_db
def test_status_and_disconnect_accept_session_authentication(client, django_capture_on_commit_callbacks):
    """Опрос статуса и отключение работают из браузера с сессией."""
    user = make_user("session-status", "session-status@example.com")
    client.force_login(user)
    client.post(reverse("users:api_push_channel_connect"))

    assert client.get(reverse("users:api_push_channel_status")).status_code == 200

    with django_capture_on_commit_callbacks(execute=True):
        with mock.patch("daily.tasks.send_push_channel_control"):
            response = client.post(reverse("users:api_push_channel_disconnect"))
    assert response.status_code == 200
    assert response.json()["status"] == "off"


@pytest.mark.django_db
def test_connect_endpoint_returns_pending_and_modal_artifacts():
    """Включение галочки создаёт канал и возвращает QR и ссылку для окна."""
    user = make_user("connect-api", "connect-api@example.com")
    client = api_client_for(user)

    response = client.post(reverse("users:api_push_channel_connect"))

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "pending"
    assert data["wait_seconds"] == 180
    assert "html" not in data
    assert 'src="/users/push-channel/qr/"' in data["artifacts_html"]
    assert "194.58.223.7" in data["artifacts_html"]
    assert "push-share-url" in data["artifacts_html"]
    user.refresh_from_db()
    assert user.push_topic is not None
    assert user.push_activation_code is not None
    assert user.fcm_notifications is False


@pytest.mark.django_db
def test_status_endpoint_tracks_confirmation():
    """Опрос статуса показывает connected после подтверждения приложением."""
    user = make_user("status-api", "status-api@example.com")
    client = api_client_for(user)
    connect_url = reverse("users:api_push_channel_connect")
    status_url = reverse("users:api_push_channel_status")

    client.post(connect_url)
    assert client.get(status_url).json()["status"] == "pending"

    APIClient().post(
        reverse("users:api_push_channel_confirm"),
        {"code": user.push_activation_code},
        format="json",
    )
    user.refresh_from_db()
    data = client.get(status_url).json()

    assert data["status"] == "connected"
    assert "html" not in data


@pytest.mark.django_db
def test_disconnect_endpoint_clears_code_and_rotates_on_next_connect(
    django_capture_on_commit_callbacks,
):
    """Отключение инвалидирует код, следующее подключение создаёт новый канал."""
    user = make_user("disconnect-api", "disconnect-api@example.com")
    client = api_client_for(user)
    client.post(reverse("users:api_push_channel_connect"))
    user.refresh_from_db()
    old_topic = user.push_topic

    with django_capture_on_commit_callbacks(execute=True):
        with mock.patch("daily.tasks.send_push_channel_control") as control_task:
            response = client.post(reverse("users:api_push_channel_disconnect"))

    control_task.delay.assert_called_once_with(user.id, "channel_disabled", old_topic)
    assert response.json()["status"] == "off"
    user.refresh_from_db()
    assert user.fcm_notifications is False
    assert user.push_activation_code is None
    assert user.push_confirmed_at is None

    response = client.post(reverse("users:api_push_channel_connect"))
    user.refresh_from_db()
    assert response.json()["status"] == "pending"
    assert user.push_topic != old_topic


@pytest.mark.django_db
def test_link_payload_roundtrip_and_page(client):
    """Ссылка несёт тот же конверт и открывает страницу с QR."""
    user = make_user("link-owner", "link-owner@example.com")
    generate_channel(user)
    url = link_payload_url(qr_payload(user))

    encoded = url.split("?d=", 1)[1]
    payload = decode_link_payload(encoded)
    assert payload["action"] == "push_channel_confirm"
    assert payload["payload"]["code"] == user.push_activation_code
    assert payload["payload"]["sender"] == "Daily Journal"
    assert payload["kid"] == "test"
    assert payload["sig"]

    response = client.get(url)
    assert response.status_code == 200
    assert "Подключение к" in response.content.decode("utf-8")

    bad = client.get(reverse("users:push_channel_link") + "?d=bad")
    assert bad.status_code == 404


@pytest.mark.django_db
def test_web_profile_form_has_editable_push_checkbox(client):
    """Галочка push-уведомлений редактируема и сохраняется формой профиля."""
    user = make_user("web-channel", "web-channel@example.com")
    client.force_login(user)
    url = reverse("users:profile")
    headers = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}

    form_html = client.get(url, **headers).content.decode("utf-8")
    assert "Push-уведомления в Rustore" in form_html
    assert "Получать уведомления в Mobilegateway." in form_html
    assert 'name="fcm_notifications"' in form_html

    response = client.post(
        url,
        {"email_notifications": "on", "fcm_notifications": "on"},
        **headers,
    )

    user.refresh_from_db()
    assert response.json()["success"] is True
    assert user.fcm_notifications is True


@pytest.mark.django_db
def test_user_me_patch_creates_channel_and_rotates_on_reenable(django_capture_on_commit_callbacks):
    """Включение через /me/ создаёт канал; повторное включение — ротирует."""
    user = make_user("me-channel", "me-channel@example.com")
    client = api_client_for(user)
    url = reverse("users:api_user_me")

    with django_capture_on_commit_callbacks(execute=False):
        response = client.patch(url, {"fcm_notifications": True}, format="json")
    user.refresh_from_db()
    assert response.status_code == 200
    assert user.fcm_notifications is True
    first_topic, first_code = user.push_topic, user.push_activation_code

    with django_capture_on_commit_callbacks(execute=True):
        with mock.patch("daily.tasks.send_push_channel_control") as control_task:
            client.patch(url, {"fcm_notifications": False}, format="json")
    control_task.delay.assert_called_once_with(user.id, "channel_disabled", first_topic)

    with django_capture_on_commit_callbacks(execute=False):
        client.patch(url, {"fcm_notifications": True}, format="json")
    user.refresh_from_db()
    assert user.push_topic != first_topic
    assert user.push_activation_code != first_code
    assert user.push_confirmed_at is None


@pytest.mark.django_db
def test_apply_notifications_change_without_channel_does_not_enqueue():
    """Пустое изменение галочки не создаёт канал и служебных задач."""
    user = make_user("no-change", "no-change@example.com")

    apply_notifications_change(user, False)

    user.refresh_from_db()
    assert user.fcm_notifications is False
    assert user.push_topic is None
