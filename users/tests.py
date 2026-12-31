"""Тесты критичных сценариев приложения users.

Покрывают регистрацию, активацию по токену, ограничения повторной отправки
письма и расчёт лимитов тарифных планов.
"""

import json
import secrets
from base64 import b64decode, urlsafe_b64decode, urlsafe_b64encode
from datetime import timedelta
from unittest import mock

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ValidationError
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
from users.device_id import normalize_device_id
from users.exceptions import DeviceIdRequired
from users.models import CustomUser, PushChannelRequest
from users.push_channel import (
    apply_notifications_change,
    channel_status,
    create_request,
    decode_link_payload,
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


def _b64_key(key) -> str:
    """Кодирует публичный Ed25519-ключ в base64url сырых байт."""
    raw = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _canonical(document: dict) -> bytes:
    """Возвращает канонические байты документа без поля sig."""
    signed = {key: value for key, value in document.items() if key != "sig"}
    return json.dumps(
        signed, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _sign(document: dict, key) -> dict:
    """Подписывает документ ключом и добавляет sig."""
    return {
        **document,
        "sig": urlsafe_b64encode(key.sign(_canonical(document)))
        .rstrip(b"=")
        .decode("ascii"),
    }


class IdentityEnv:
    """Тестовая пара root/intermediate и ключ устройства."""

    def __init__(self, root, issuer, device, issuer_doc):
        """Сохраняет ключи и подписанный intermediate-документ."""
        self.root = root
        self.issuer = issuer
        self.device = device
        self.issuer_doc = issuer_doc


@pytest.fixture
def identity_env(settings):
    """Готовит доверенные ключи и кладёт intermediate в локальный кэш."""
    root = Ed25519PrivateKey.generate()
    issuer = Ed25519PrivateKey.generate()
    device = Ed25519PrivateKey.generate()
    future = (timezone.now() + timedelta(days=1)).isoformat().replace("+00:00", "Z")
    issuer_doc = _sign(
        {
            "v": 1,
            "kid": "iss-1",
            "pub_key": _b64_key(issuer),
            "issued_at": timezone.now().isoformat().replace("+00:00", "Z"),
            "expires_at": future,
        },
        root,
    )
    settings.IDENTITY_ROOT_KEY = _b64_key(root)
    settings.IDENTITY_ISSUER_PUB_KEY = _b64_key(issuer)
    settings.IDENTITY_ISSUER_KID = "iss-1"
    cache.clear()
    cache.set("identity:issuer", issuer_doc, 3600)
    cache.delete("identity:revocations")
    return IdentityEnv(root, issuer, device, issuer_doc)


TRUSTED_DEVICE_ID = "dev_" + "a" * 32


def set_trusted_device(user, device_id: str = TRUSTED_DEVICE_ID) -> None:
    """Устанавливает пользователю валидный device_id."""
    user.trusted_device_id = device_id
    user.save(update_fields=["trusted_device_id"])


def make_identity(env: IdentityEnv, device_id: str = TRUSTED_DEVICE_ID) -> dict:
    """Выдаёт подписанное удостоверение тестового устройства."""
    future = (timezone.now() + timedelta(days=1)).isoformat().replace("+00:00", "Z")
    return _sign(
        {
            "v": 1,
            "kind": "device_identity",
            "device_id": device_id,
            "pub_key": _b64_key(env.device),
            "issuer_kid": "iss-1",
            "issued_at": timezone.now().isoformat().replace("+00:00", "Z"),
            "expires_at": future,
            "nonce": "idn-" + secrets.token_urlsafe(8),
        },
        env.issuer,
    )


def make_proof(
    env: IdentityEnv,
    identity: dict,
    *,
    nonce: str | None = None,
    request_id: str | None = None,
) -> dict:
    """Формирует подписанное proof устройства для запроса confirm/.

    Подпись всегда включает request_id (актуальный контракт v4);
    ``request_id=None`` используется только в тесте отклонения старой подписи.
    """
    document = {
        "device_id": identity["device_id"],
        "identity": identity,
        "timestamp": timezone.now().isoformat().replace("+00:00", "Z"),
        "nonce": nonce or "nonce-" + secrets.token_urlsafe(8),
    }
    if request_id is not None:
        document["request_id"] = request_id
    return _sign(document, env.device)


def confirm_request(user, env: IdentityEnv, *, request=None, proof=None):
    """Отправляет валидный запрос подтверждения v4 через API."""
    if not user.trusted_device_id:
        set_trusted_device(user)
    if request is None:
        request = create_request(user)
    if proof is None:
        proof = make_proof(
            env,
            make_identity(env, user.trusted_device_id),
            request_id=request.request_id,
        )
    return APIClient().post(
        reverse("users:api_push_channel_confirm"),
        {"request_id": request.request_id, **proof},
        format="json",
    )


@pytest.mark.django_db
def test_generate_channel_is_idempotent():
    """Повторная генерация не меняет уже выданный топик."""
    user = make_user("channel-owner", "channel-owner@example.com")

    generate_channel(user)
    topic = user.push_topic
    generate_channel(user)
    user.refresh_from_db()

    assert topic.startswith("dj_")
    assert user.push_topic == topic
    assert "..." in mask_secret(topic)
    assert topic[-6:] in mask_secret(topic)


@pytest.mark.django_db
def test_qr_envelope_v4_has_no_secret_and_is_signed():
    """Конверт v4 подписан, не несёт секретов и содержит сертификат."""
    user = make_user("qr-owner", "qr-owner@example.com")
    set_trusted_device(user)
    generate_channel(user)

    payload = qr_payload(user)

    assert payload["v"] == 4
    assert payload["action"] == "push_channel_confirm"
    assert payload["provider"] == "daily_journal"
    assert payload["endpoint"] == "https://194.58.223.7/users/api/v1/push-channel/confirm/"
    assert payload["cert"] == settings.PUSH_CHANNEL_CERT
    assert payload["cert_sig"] == settings.PUSH_CHANNEL_CERT_SIG
    assert payload["request_id"]
    assert payload["expires_at"].endswith("Z")
    assert payload["sig"]
    for secret in ("code", "payload", "sender", "push_topic", "wait_until"):
        assert secret not in payload
    assert user.push_topic not in json.dumps(payload)
    assert qr_png(payload).getvalue().startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.django_db
def test_qr_envelope_signature_is_verifiable():
    """Подпись конверта проверяется и ломается при изменении поля."""
    user = make_user("sign-owner", "sign-owner@example.com")
    set_trusted_device(user)
    generate_channel(user)
    payload = qr_payload(user)
    signature = urlsafe_b64decode(payload["sig"] + "=" * (-len(payload["sig"]) % 4))

    key = serialization.load_pem_private_key(
        b64decode(settings.PUSH_CHANNEL_SIGNING_KEY), password=None
    )
    key.public_key().verify(signature, _canonical(payload))

    changed = dict(payload, provider="other")
    with pytest.raises(InvalidSignature):
        key.public_key().verify(signature, _canonical(changed))


@pytest.mark.django_db
def test_cert_signature_is_verifiable_by_root():
    """Сертификат провайдера подписан реальным root-ключом."""
    root = Ed25519PublicKey.from_public_bytes(
        urlsafe_b64decode(settings.IDENTITY_ROOT_KEY + "==")
    )
    sig = urlsafe_b64decode(settings.PUSH_CHANNEL_CERT_SIG + "==")
    root.verify(sig, _canonical(settings.PUSH_CHANNEL_CERT))


@pytest.mark.django_db
def test_proof_signature_includes_request_id(identity_env):
    """Proof, подписанный вместе с request_id, проходит подтверждение."""
    user = make_user("proof-with-id", "proof-with-id@example.com")
    generate_channel(user)
    set_trusted_device(user)
    request = create_request(user)
    proof = make_proof(
        identity_env,
        make_identity(identity_env, TRUSTED_DEVICE_ID),
        request_id=request.request_id,
    )

    response = confirm_request(user, identity_env, request=request, proof=proof)
    assert response.status_code == 200


@pytest.mark.django_db
def test_proof_signature_without_request_id_rejected(identity_env):
    """Proof, подписанный без request_id, отклоняется."""
    user = make_user("proof-strict", "proof-strict@example.com")
    generate_channel(user)
    set_trusted_device(user)
    request = create_request(user)
    proof = make_proof(identity_env, make_identity(identity_env, TRUSTED_DEVICE_ID))

    response = confirm_request(user, identity_env, request=request, proof=proof)

    assert response.status_code == 401
    assert response.json()["error"] == "invalid_proof"


@pytest.mark.django_db
def test_proof_signature_bound_to_request_id(identity_env):
    """Proof, подписанный с другим request_id, не проходит."""
    from users.exceptions import InvalidIdentityProof
    from users.push_channel import confirm_channel

    user = make_user("proof-bound", "proof-bound@example.com")
    generate_channel(user)
    set_trusted_device(user)
    request = create_request(user)
    proof = make_proof(
        identity_env,
        make_identity(identity_env, TRUSTED_DEVICE_ID),
        request_id="other-request-id",
    )

    with pytest.raises(InvalidIdentityProof):
        confirm_channel(request.request_id, proof)


@pytest.mark.django_db
def test_confirm_endpoint_returns_signed_response(identity_env):
    """Подтверждение v4 возвращает подписанный ответ с топиком."""
    user = make_user("confirm-api", "confirm-api@example.com")
    generate_channel(user)
    set_trusted_device(user)
    request = create_request(user)

    response = confirm_request(user, identity_env, request=request)

    assert response.status_code == 200
    data = response.json()
    assert data["v"] == 1
    assert data["provider"] == "daily_journal"
    assert data["push_topic"] == user.push_topic
    assert data["sender"] == "Daily Journal"
    assert data["request_id"] == request.request_id
    assert data["sig"]
    key = serialization.load_pem_private_key(
        b64decode(settings.PUSH_CHANNEL_SIGNING_KEY), password=None
    )
    key.public_key().verify(urlsafe_b64decode(data["sig"] + "=="), _canonical(data))

    user.refresh_from_db()
    assert user.fcm_notifications is True
    assert user.push_confirmed_at is not None
    assert channel_status(user) == "connected"


@pytest.mark.django_db
def test_confirm_rejects_unknown_request_and_bad_proof(identity_env):
    """Неизвестная заявка — 400, неверная подпись proof — 401."""
    user = make_user("confirm-bad", "confirm-bad@example.com")
    generate_channel(user)
    set_trusted_device(user)

    proof = make_proof(identity_env, make_identity(identity_env))
    response = APIClient().post(
        reverse("users:api_push_channel_confirm"),
        {"request_id": "unknown", **proof},
        format="json",
    )
    assert response.status_code == 404
    assert response.json()["error"] == "unknown_request"
    assert "push_topic" not in response.json()

    request = create_request(user)
    bad = dict(proof)
    bad["sig"] = "bad"
    response = APIClient().post(
        reverse("users:api_push_channel_confirm"),
        {"request_id": request.request_id, **bad},
        format="json",
    )
    assert response.status_code == 401
    assert "push_topic" not in response.json()


@pytest.mark.django_db
def test_create_request_requires_trusted_device_id():
    """Без device_id QR не выдаётся и заявка не создаётся."""
    user = make_user("no-device", "no-device@example.com")

    with pytest.raises(DeviceIdRequired):
        create_request(user)
    assert not PushChannelRequest.objects.filter(user=user).exists()


@pytest.mark.django_db
def test_device_id_normalization():
    """device_id приводится к нижнему регистру и проверяется по формату."""
    assert normalize_device_id("  DEV_ABCDEF0123456789ABCDEF0123456789  ") == (
        "dev_abcdef0123456789abcdef0123456789"
    )
    with pytest.raises(ValidationError):
        normalize_device_id("dev_short")
    with pytest.raises(ValidationError):
        normalize_device_id("12345")


@pytest.mark.django_db
def test_confirm_rejects_untrusted_device_without_burning_request(identity_env):
    """Чужое устройство получает 403, заявка остаётся пригодной."""
    user = make_user("untrusted", "untrusted@example.com")
    generate_channel(user)
    set_trusted_device(user)
    request = create_request(user)

    identity = make_identity(identity_env, "dev_" + "b" * 32)
    response = confirm_request(
        user,
        identity_env,
        request=request,
        proof=make_proof(identity_env, identity, request_id=request.request_id),
    )

    assert response.status_code == 403
    assert response.json() == {"error": "device_not_allowed", "detail": "Устройство не доверенное"}
    request.refresh_from_db()
    assert request.used_at is None
    user.refresh_from_db()
    assert user.fcm_notifications is False

    # Та же заявка всё ещё работает для доверенного устройства.
    assert confirm_request(user, identity_env, request=request).status_code == 200


@pytest.mark.django_db
def test_confirm_rejects_identity_mismatch(identity_env):
    """Подмена identity.device_id даёт 403 identity_mismatch."""
    user = make_user("id-mismatch", "id-mismatch@example.com")
    generate_channel(user)
    set_trusted_device(user)
    request = create_request(user)

    identity = make_identity(identity_env, "dev_" + "c" * 32)
    proof = _sign(
        {
            "request_id": request.request_id,
            "device_id": TRUSTED_DEVICE_ID,
            "identity": identity,
            "timestamp": timezone.now().isoformat().replace("+00:00", "Z"),
            "nonce": "nonce-mismatch-" + secrets.token_urlsafe(8),
        },
        identity_env.device,
    )
    response = confirm_request(user, identity_env, request=request, proof=proof)

    assert response.status_code == 403
    assert response.json()["error"] == "identity_mismatch"
    request.refresh_from_db()
    assert request.used_at is None


@pytest.mark.django_db
def test_confirm_rejects_changed_trusted_device_after_qr(identity_env):
    """Смена device_id после выдачи QR ломает подтверждение старым QR."""
    user = make_user("changed-device", "changed-device@example.com")
    generate_channel(user)
    set_trusted_device(user)
    request = create_request(user)

    set_trusted_device(user, "dev_" + "d" * 32)
    proof = make_proof(
        identity_env,
        make_identity(identity_env, TRUSTED_DEVICE_ID),
        request_id=request.request_id,
    )
    response = confirm_request(user, identity_env, request=request, proof=proof)

    assert response.status_code == 403
    assert response.json()["error"] == "device_not_allowed"
    request.refresh_from_db()
    assert request.used_at is None


@pytest.mark.django_db
def test_confirm_rejects_replayed_request_and_nonce(identity_env):
    """Повтор request_id даёт 409, повтор nonce — 401."""
    user = make_user("confirm-replay", "confirm-replay@example.com")
    generate_channel(user)
    set_trusted_device(user)
    request = create_request(user)
    identity = make_identity(identity_env)
    proof = make_proof(identity_env, identity, request_id=request.request_id)

    first = confirm_request(user, identity_env, request=request, proof=proof)
    assert first.status_code == 200

    second = confirm_request(user, identity_env, request=request, proof=proof)
    assert second.status_code == 409

    other_request = create_request(user)
    replay_nonce = confirm_request(
        user,
        identity_env,
        request=other_request,
        proof=make_proof(
            identity_env,
            identity,
            nonce=proof["nonce"],
            request_id=other_request.request_id,
        ),
    )
    assert replay_nonce.status_code == 401


@pytest.mark.django_db
def test_confirm_endpoint_is_throttled(identity_env):
    """После десяти попыток с одного IP confirm отвечает 429."""
    user = make_user("throttled", "throttled@example.com")
    generate_channel(user)
    set_trusted_device(user)
    cache.clear()
    cache.set("identity:issuer", identity_env.issuer_doc, 3600)
    url = reverse("users:api_push_channel_confirm")

    for index in range(10):
        request = create_request(user)
        proof = make_proof(
            identity_env,
            make_identity(identity_env, TRUSTED_DEVICE_ID),
            nonce=f"nonce-throttled-{index}",
            request_id=request.request_id,
        )
        response = APIClient().post(
            url,
            {"request_id": request.request_id, **proof},
            format="json",
            REMOTE_ADDR="10.9.8.7",
        )
        assert response.status_code == 200

    response = APIClient().post(
        url, {"request_id": "any", **proof}, format="json", REMOTE_ADDR="10.9.8.7"
    )
    assert response.status_code == 429
    cache.clear()


@pytest.mark.django_db
def test_request_expires_and_is_single_use(identity_env):
    """Истёкшая заявка не подтверждается, использованная — не переиспользуется."""
    user = make_user("expired-request", "expired-request@example.com")
    generate_channel(user)
    set_trusted_device(user)
    request = create_request(user)
    request.expires_at = timezone.now() - timedelta(seconds=1)
    request.save(update_fields=["expires_at"])

    response = confirm_request(user, identity_env, request=request)
    assert response.status_code == 400

    request.expires_at = timezone.now() + timedelta(seconds=100)
    request.save(update_fields=["expires_at"])
    assert confirm_request(user, identity_env, request=request).status_code == 200
    assert confirm_request(user, identity_env, request=request).status_code == 409


@pytest.mark.django_db
def test_qr_view_requires_login_and_works_before_connection(client):
    """QR доступен владельцу ещё до подтверждения и не кэшируется."""
    url = reverse("users:push_channel_qr")
    user = make_user("qr-view", "qr-view@example.com")
    set_trusted_device(user)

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
    set_trusted_device(user)
    client.force_login(user)

    response = client.post(reverse("users:api_push_channel_connect"))

    assert response.status_code == 200
    assert response.json()["status"] == "pending"


@pytest.mark.django_db
def test_status_and_disconnect_accept_session_authentication(client, django_capture_on_commit_callbacks):
    """Опрос статуса и отключение работают из браузера с сессией."""
    user = make_user("session-status", "session-status@example.com")
    set_trusted_device(user)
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
    set_trusted_device(user)
    client = api_client_for(user)

    response = client.post(reverse("users:api_push_channel_connect"))

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "pending"
    assert data["wait_seconds"] == 170
    assert "html" not in data
    assert 'src="/users/push-channel/qr/"' in data["artifacts_html"]
    assert "194.58.223.7" in data["artifacts_html"]
    assert "push-share-url" in data["artifacts_html"]
    user.refresh_from_db()
    assert user.push_topic is not None
    assert user.fcm_notifications is False
    assert PushChannelRequest.objects.filter(user=user, used_at__isnull=True).exists()


@pytest.mark.django_db
def test_connect_endpoint_saves_typed_device_id_before_creating_request():
    """Включение галочки сохраняет введённый device_id до создания QR."""
    user = make_user("connect-device", "connect-device@example.com")
    set_trusted_device(user, "dev_" + "0" * 32)
    client = api_client_for(user)
    new_device_id = "DEV_" + "F" * 32

    response = client.post(
        reverse("users:api_push_channel_connect"),
        {"trusted_device_id": new_device_id},
        format="json",
    )

    assert response.status_code == 200
    assert response.json()["status"] == "pending"
    user.refresh_from_db()
    assert user.trusted_device_id == "dev_" + "f" * 32
    assert PushChannelRequest.objects.filter(user=user, used_at__isnull=True).exists()


@pytest.mark.django_db
def test_connect_endpoint_rejects_invalid_typed_device_id():
    """Невалидный device_id не сохраняется и не создаёт заявку."""
    user = make_user("connect-bad-device", "connect-bad-device@example.com")
    set_trusted_device(user)
    client = api_client_for(user)

    response = client.post(
        reverse("users:api_push_channel_connect"),
        {"trusted_device_id": "dev_short"},
        format="json",
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_device_id"
    assert "device_id" in response.json()["detail"]
    user.refresh_from_db()
    assert user.trusted_device_id == TRUSTED_DEVICE_ID
    assert not PushChannelRequest.objects.filter(user=user).exists()
    assert user.push_topic is None


@pytest.mark.django_db
def test_status_endpoint_tracks_confirmation(identity_env):
    """Опрос статуса показывает connected после подтверждения приложением."""
    user = make_user("status-api", "status-api@example.com")
    set_trusted_device(user)
    client = api_client_for(user)
    connect_url = reverse("users:api_push_channel_connect")
    status_url = reverse("users:api_push_channel_status")

    client.post(connect_url)
    assert client.get(status_url).json()["status"] == "pending"

    assert confirm_request(user, identity_env).status_code == 200
    user.refresh_from_db()
    data = client.get(status_url).json()

    assert data["status"] == "connected"
    assert "html" not in data


@pytest.mark.django_db
def test_disconnect_endpoint_clears_request_and_rotates_on_next_connect(
    django_capture_on_commit_callbacks,
):
    """Отключение инвалидирует заявку, следующее подключение ротирует канал."""
    user = make_user("disconnect-api", "disconnect-api@example.com")
    set_trusted_device(user)
    client = api_client_for(user)
    client.post(reverse("users:api_push_channel_connect"))
    user.refresh_from_db()
    old_topic = user.push_topic
    assert PushChannelRequest.objects.filter(user=user).exists()

    with django_capture_on_commit_callbacks(execute=True):
        with mock.patch("daily.tasks.send_push_channel_control") as control_task:
            response = client.post(reverse("users:api_push_channel_disconnect"))

    control_task.delay.assert_called_once_with(user.id, "channel_disabled", old_topic)
    assert response.json()["status"] == "off"
    user.refresh_from_db()
    assert user.fcm_notifications is False
    assert user.push_confirmed_at is None
    assert not PushChannelRequest.objects.filter(user=user, used_at__isnull=True).exists()

    response = client.post(reverse("users:api_push_channel_connect"))
    user.refresh_from_db()
    assert response.json()["status"] == "pending"
    assert user.push_topic != old_topic


@pytest.mark.django_db
def test_link_payload_roundtrip_and_page(client):
    """Ссылка несёт тот же конверт v4 и открывает страницу с QR."""
    user = make_user("link-owner", "link-owner@example.com")
    set_trusted_device(user)
    generate_channel(user)
    url = link_payload_url(qr_payload(user))

    encoded = url.split("?d=", 1)[1]
    payload = decode_link_payload(encoded)
    assert payload["v"] == 4
    assert payload["action"] == "push_channel_confirm"
    assert payload["provider"] == "daily_journal"
    assert payload["cert"]["provider"] == "daily_journal"
    assert payload["request_id"]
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
    set_trusted_device(user)
    client = api_client_for(user)
    url = reverse("users:api_user_me")

    with django_capture_on_commit_callbacks(execute=False):
        response = client.patch(url, {"fcm_notifications": True}, format="json")
    user.refresh_from_db()
    assert response.status_code == 200
    assert user.fcm_notifications is True
    first_topic = user.push_topic
    assert PushChannelRequest.objects.filter(user=user).exists()

    with django_capture_on_commit_callbacks(execute=True):
        with mock.patch("daily.tasks.send_push_channel_control") as control_task:
            client.patch(url, {"fcm_notifications": False}, format="json")
    control_task.delay.assert_called_once_with(user.id, "channel_disabled", first_topic)

    with django_capture_on_commit_callbacks(execute=False):
        client.patch(url, {"fcm_notifications": True}, format="json")
    user.refresh_from_db()
    assert user.push_topic != first_topic
    assert user.push_confirmed_at is None


@pytest.mark.django_db
def test_apply_notifications_change_without_channel_does_not_enqueue():
    """Пустое изменение галочки не создаёт канал и служебных задач."""
    user = make_user("no-change", "no-change@example.com")

    apply_notifications_change(user, False)

    user.refresh_from_db()
    assert user.fcm_notifications is False
    assert user.push_topic is None
