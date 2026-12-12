"""Тесты критичных сценариев приложения daily.

Покрывают лимиты тарифов, фильтрацию задач, инлайн-обновление статуса,
изоляцию пользовательских данных, контракт API и конвейер уведомлений Celery.
"""

import json
from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from daily.models import Bookmark, NotificationAttempt, Task
from daily.serializers import TaskUpdateSerializer
from daily.services import ReminderNotificationService, TaskService
from daily.tasks import (
    check_daily_reminders,
    send_rustore_notification,
    send_rustore_notification_to_tokens,
    subscribe_rustore_topic,
    sync_rustore_subscriptions,
    unsubscribe_rustore_token,
)
from tests.factories import BookmarkFactory, RustoreDeviceFactory, TaskFactory

# =============================================================================
# СОЗДАНИЕ ЗАДАЧ И ЛИМИТЫ ТАРИФА
# =============================================================================


@pytest.mark.django_db
def test_task_create_view_creates_task_for_current_user(auth_client, user):
    bookmark = BookmarkFactory(owner=user)

    response = auth_client.post(
        reverse("daily:task_create"),
        data=json.dumps({"title": "  Новая задача  ", "bookmark_id": bookmark.id}),
        content_type="application/json",
    )

    assert response.status_code == 200

    task = Task.objects.get(title="Новая задача")
    assert task.owner == user
    assert task.bookmark == bookmark


@pytest.mark.django_db
def test_task_create_view_enforces_tariff_limit(auth_client, user):
    bookmark = BookmarkFactory(owner=user)
    limit = user.tariff_plan.max_tasks
    TaskFactory.create_batch(limit, bookmark=bookmark, owner=user)

    response = auth_client.post(
        reverse("daily:task_create"),
        data=json.dumps({"title": "Сверх лимита", "bookmark_id": bookmark.id}),
        content_type="application/json",
    )

    assert response.json()["status"] == "limit_error"
    assert Task.objects.filter(bookmark=bookmark).count() == limit


@pytest.mark.django_db
def test_task_create_view_requires_existing_bookmark(auth_client, user):
    BookmarkFactory(owner=user)

    response = auth_client.post(
        reverse("daily:task_create"),
        data=json.dumps({"title": "Без закладки", "bookmark_id": 999_999}),
        content_type="application/json",
    )

    assert response.status_code == 404


# =============================================================================
# ЗАКЛАДКИ
# =============================================================================


@pytest.mark.django_db
def test_bookmark_create_view_enforces_tariff_limit(auth_client, user):
    limit = user.tariff_plan.max_bookmarks
    BookmarkFactory.create_batch(limit, owner=user)

    response = auth_client.post(
        reverse("daily:bookmark_create"),
        {"title": "Лишняя", "description": "Не должна создаться"},
    )

    assert response.status_code == 200
    assert Bookmark.objects.filter(owner=user).count() == limit


@pytest.mark.django_db
def test_bookmark_create_view_creates_bookmark(auth_client, user):
    response = auth_client.post(
        reverse("daily:bookmark_create"),
        {"title": "Новая закладка", "description": "Описание"},
    )

    assert response.status_code == 302
    assert Bookmark.objects.filter(owner=user, title="Новая закладка").exists()


# =============================================================================
# СЕРВИСНЫЙ СЛОЙ: ФИЛЬТРАЦИЯ, СОРТИРОВКА, ИЗОЛЯЦИЯ
# =============================================================================


@pytest.mark.django_db
def test_task_service_filters_sorts_and_isolates_users(user, other_user):
    bookmark = BookmarkFactory(owner=user)
    alpha = TaskFactory(bookmark=bookmark, owner=user, title="Альфа")
    beta = TaskFactory(bookmark=bookmark, owner=user, title="Бета")

    foreign_bookmark = BookmarkFactory(owner=other_user)
    TaskFactory(bookmark=foreign_bookmark, owner=other_user, title="Чужая задача")

    sorted_context = TaskService.get_task_list_context(user, {"sort": "name_asc"})
    assert [task.title for task in sorted_context["tasks"]] == ["Альфа", "Бета"]
    assert [item.id for item in sorted_context["bookmarks"]] == [bookmark.id]

    # Подстрока без различий в регистре: результат одинаков и на SQLite, и на PostgreSQL.
    filtered_context = TaskService.get_task_list_context(user, {"title": "льф"})
    assert list(filtered_context["tasks"]) == [alpha]

    # Чужой ID закладки игнорируется — показывается первая закладка пользователя.
    foreign_context = TaskService.get_task_list_context(
        user, {"bookmark": str(foreign_bookmark.id)}
    )
    assert foreign_context["current_bookmark"] == bookmark
    assert beta in list(foreign_context["tasks"])


@pytest.mark.django_db
def test_task_service_filters_by_status_flag(user):
    bookmark = BookmarkFactory(owner=user)
    TaskFactory(bookmark=bookmark, owner=user)
    completed = TaskFactory(
        bookmark=bookmark,
        owner=user,
        status_flag=Task.StatusChoices.COMPLETED,
    )

    context = TaskService.get_task_list_context(
        user, {"flag": str(Task.StatusChoices.COMPLETED)}
    )

    assert list(context["tasks"]) == [completed]


# =============================================================================
# API: КОНТРАКТ ОТВЕТА
# =============================================================================


@pytest.mark.django_db
def test_task_list_api_returns_meta_and_tasks(auth_client, user):
    """Фронтенд (status-polling.js) ожидает results.meta и results.tasks."""
    bookmark = BookmarkFactory(owner=user)
    TaskFactory(bookmark=bookmark, owner=user, title="Проверка API")

    response = auth_client.get(reverse("daily:task_list_api"))

    assert response.status_code == 200
    payload = response.json()
    assert payload["results"]["meta"]["bookmarks"][0]["title"] == bookmark.title
    assert [task["title"] for task in payload["results"]["tasks"]] == ["Проверка API"]


@pytest.mark.django_db
def test_task_list_api_requires_authentication(client):
    response = client.get(reverse("daily:task_list_api"))

    assert response.status_code in (401, 403)


# =============================================================================
# ИНЛАЙН-ОБНОВЛЕНИЕ СТАТУСА
# =============================================================================


@pytest.mark.django_db
def test_status_update_allows_only_completed_transition(auth_client, user):
    bookmark = BookmarkFactory(owner=user)
    task = TaskFactory(bookmark=bookmark, owner=user)

    forbidden = auth_client.post(
        reverse("daily:update_task_status"),
        {"task_id": task.id, "status_flag": Task.StatusChoices.IN_PROGRESS},
    )
    assert forbidden.status_code == 400

    allowed = auth_client.post(
        reverse("daily:update_task_status"),
        {"task_id": task.id, "status_flag": Task.StatusChoices.COMPLETED},
    )
    assert allowed.status_code == 200

    task.refresh_from_db()
    assert task.status_flag == Task.StatusChoices.COMPLETED
    assert task.status_changed_at is not None

    repeated = auth_client.post(
        reverse("daily:update_task_status"),
        {"task_id": task.id, "status_flag": Task.StatusChoices.COMPLETED},
    )
    assert repeated.status_code == 400


# =============================================================================
# КАНАЛ RUSTORE PUSH
# =============================================================================


def make_rustore_attempt(user):
    """Создаёт задачу с наступившим напоминанием и ожидающую попытку RuStore."""
    task = TaskFactory(owner=user, reminder_at=timezone.now() - timedelta(minutes=1))
    attempt = NotificationAttempt.objects.create(
        task=task,
        channel=NotificationAttempt.CHANNEL_RUSTORE,
        status=NotificationAttempt.STATUS_PENDING,
        scheduled_for=task.reminder_at,
    )
    return attempt, task


def topics_response(status_code: int, body: dict | None = None):
    """Возвращает мок ответа RuStore Topics API."""
    response = Mock(status_code=status_code, text="Ответ RuStore")
    response.json.return_value = body or {}
    return response


@pytest.mark.django_db
def test_rustore_channel_enqueues_attempt_for_active_device(
    django_capture_on_commit_callbacks, user
):
    """При включённом флаге и активном токене создаётся попытка публикации в топик."""
    user.email_notifications = False
    user.fcm_notifications = True
    user.save(update_fields=["email_notifications", "fcm_notifications"])
    RustoreDeviceFactory(user=user)
    task = TaskFactory(owner=user, reminder_at=timezone.now() - timedelta(minutes=1))

    with patch("daily.services._dispatch") as dispatch:
        with django_capture_on_commit_callbacks(execute=True):
            assert ReminderNotificationService()._process_new_reminders() == 1

    attempt = NotificationAttempt.objects.get(
        task=task, channel=NotificationAttempt.CHANNEL_RUSTORE
    )
    assert attempt.status == NotificationAttempt.STATUS_PENDING
    assert attempt.scheduled_for == task.reminder_at
    items = dispatch.call_args.args[0]
    assert len(items) == 1
    celery_task, kwargs = items[0]
    assert celery_task is send_rustore_notification
    assert kwargs["topic"] == f"user-{user.id}"
    assert "tokens" not in kwargs
    assert kwargs["task_id"] == task.id


@pytest.mark.django_db
@override_settings(RUSTORE_DELIVERY_MODE="token")
def test_rustore_token_mode_uses_legacy_task(
    django_capture_on_commit_callbacks, user
):
    """Резервный режим отправляет задачу по токенам, а не в топик."""
    user.email_notifications = False
    user.fcm_notifications = True
    user.save(update_fields=["email_notifications", "fcm_notifications"])
    device = RustoreDeviceFactory(user=user)
    TaskFactory(owner=user, reminder_at=timezone.now() - timedelta(minutes=1))

    with patch("daily.services._dispatch") as dispatch:
        with django_capture_on_commit_callbacks(execute=True):
            ReminderNotificationService()._process_new_reminders()

    celery_task, kwargs = dispatch.call_args.args[0][0]
    assert celery_task is send_rustore_notification_to_tokens
    assert kwargs["tokens"] == [device.token]


@pytest.mark.django_db
def test_rustore_channel_skipped_when_flag_disabled(
    django_capture_on_commit_callbacks, user
):
    """Без флага fcm_notifications попытка RuStore не создаётся."""
    user.email_notifications = False
    user.save(update_fields=["email_notifications"])
    RustoreDeviceFactory(user=user)
    TaskFactory(owner=user, reminder_at=timezone.now() - timedelta(minutes=1))

    with django_capture_on_commit_callbacks(execute=False):
        assert ReminderNotificationService()._process_new_reminders() == 1

    assert not NotificationAttempt.objects.filter(
        channel=NotificationAttempt.CHANNEL_RUSTORE
    ).exists()


@pytest.mark.django_db
def test_rustore_channel_skipped_without_active_device(
    django_capture_on_commit_callbacks, user
):
    """Неактивный токен не попадает в рассылку."""
    user.email_notifications = False
    user.fcm_notifications = True
    user.save(update_fields=["email_notifications", "fcm_notifications"])
    RustoreDeviceFactory(user=user, is_active=False)
    TaskFactory(owner=user, reminder_at=timezone.now() - timedelta(minutes=1))

    with django_capture_on_commit_callbacks(execute=False):
        assert ReminderNotificationService()._process_new_reminders() == 1

    assert not NotificationAttempt.objects.filter(
        channel=NotificationAttempt.CHANNEL_RUSTORE
    ).exists()


@pytest.mark.django_db
def test_send_rustore_notification_publishes_to_topic(user):
    """Успешная публикация фиксируется как доставка и формирует верный payload."""
    attempt, task = make_rustore_attempt(user)
    topic = f"user-{user.id}"

    with patch(
        "users.rustore_topics.requests.post",
        return_value=topics_response(200, {"message": "success"}),
    ) as post:
        send_rustore_notification(
            attempt.id, topic, "Позвонить в банк", "2026-12-11 14:30", False, task.id
        )

    attempt.refresh_from_db()
    assert attempt.status == NotificationAttempt.STATUS_SENT
    assert attempt.sent_at is not None
    assert attempt.attempts == 1

    assert post.call_count == 1
    assert post.call_args.args[0] == (
        f"https://vkpns-topics.rustore.ru/v1/projects/test-project/topics/{topic}/publish"
    )
    kwargs = post.call_args.kwargs
    assert kwargs["headers"]["Authorization"] == "Bearer test-service-token"
    assert kwargs["timeout"] == 15

    message = kwargs["json"]["message"]
    assert "token" not in message
    assert message["notification"]["title"] == "Напоминание — Daily Journal"
    assert "Позвонить в банк" in message["notification"]["body"]
    assert "2026-12-11 14:30" in message["notification"]["body"]
    assert message["data"] == {
        "task_id": str(task.id),
        "type": "reminder",
        "deadline": "2026-12-11 14:30",
        "is_late": "0",
    }
    assert message["android"] == {"ttl": "1h"}


@pytest.mark.django_db
def test_send_rustore_notification_marks_late_payload(user):
    """Пропущенное напоминание помечается в заголовке и в data."""
    attempt, _ = make_rustore_attempt(user)

    with patch(
        "users.rustore_topics.requests.post",
        return_value=topics_response(200, {"message": "success"}),
    ) as post:
        send_rustore_notification(attempt.id, f"user-{user.id}", "Задача", "дедлайн", True, 7)

    message = post.call_args.kwargs["json"]["message"]
    assert message["notification"]["title"] == "Пропущенное напоминание — Daily Journal"
    assert "⚠️ Пропущенное напоминание!" in message["notification"]["body"]
    assert message["data"]["is_late"] == "1"


@pytest.mark.django_db
def test_send_rustore_notification_permission_error_is_terminal(user):
    """403 FORBIDDEN — терминальная ошибка: ретрай не нужен, ошибка в attempt."""
    attempt, _ = make_rustore_attempt(user)
    body = {"error": {"status": "FORBIDDEN", "message": "s2s token invalid"}}

    with (
        patch("users.rustore_topics.requests.post", return_value=topics_response(403, body)),
        patch.object(send_rustore_notification, "retry") as retry,
    ):
        send_rustore_notification(attempt.id, f"user-{user.id}", "Задача", "дедлайн")

    attempt.refresh_from_db()
    assert attempt.status == NotificationAttempt.STATUS_FAILED
    assert "FORBIDDEN" in attempt.error_message
    retry.assert_not_called()


@pytest.mark.django_db
def test_send_rustore_notification_retries_on_too_many_requests(user):
    """429 TOO_MANY_REQUESTS leads to Celery retry."""
    attempt, _ = make_rustore_attempt(user)

    with (
        patch(
            "users.rustore_topics.requests.post",
            return_value=topics_response(429, {"error": {"status": "TOO_MANY_REQUESTS"}}),
        ),
        patch.object(
            send_rustore_notification, "retry", side_effect=RuntimeError("retry")
        ) as retry,
        pytest.raises(RuntimeError, match="retry"),
    ):
        send_rustore_notification(attempt.id, f"user-{user.id}", "Задача", "дедлайн")

    retry.assert_called_once()
    attempt.refresh_from_db()
    assert attempt.status == NotificationAttempt.STATUS_FAILED


@pytest.mark.django_db
def test_send_rustore_notification_without_credentials_is_terminal(user):
    """Отсутствие project_id/ss_token не приводит к сетевому запросу."""
    attempt, _ = make_rustore_attempt(user)

    with (
        override_settings(RUSTORE_PROJECT_ID=None),
        patch("users.rustore_topics.requests.post") as post,
    ):
        send_rustore_notification(attempt.id, f"user-{user.id}", "Задача", "дедлайн")

    post.assert_not_called()
    attempt.refresh_from_db()
    assert attempt.status == NotificationAttempt.STATUS_FAILED
    assert "RUSTORE_PROJECT_ID" in attempt.error_message


@pytest.mark.django_db
def test_subscribe_rustore_topic_marks_device_subscribed(user):
    """Успешная подписка обновляет состояние устройства."""
    device = RustoreDeviceFactory(user=user)

    with patch(
        "users.rustore_topics.requests.post",
        return_value=topics_response(200, {"message": "success"}),
    ) as post:
        subscribe_rustore_topic(device.id)

    device.refresh_from_db()
    assert device.is_subscribed is True
    assert device.synced_at is not None
    assert post.call_args.args[0].endswith(
        f"/topics/user-{user.id}/batch_subscribe"
    )
    assert post.call_args.kwargs["json"] == {"push_tokens": [device.token]}


@pytest.mark.django_db
def test_subscribe_rustore_topic_deactivates_token_from_errors(user):
    """Токен из ответа errors деактивируется."""
    device = RustoreDeviceFactory(user=user)
    body = {
        "message": "1 error(s)",
        "errors": [
            {
                "push_token": device.token,
                "error": {"status": "NOT_FOUND", "message": "token not found"},
            }
        ],
    }

    with patch("users.rustore_topics.requests.post", return_value=topics_response(200, body)):
        subscribe_rustore_topic(device.id)

    device.refresh_from_db()
    assert device.is_active is False
    assert device.is_subscribed is False
    assert device.token in device.subscription_error


@pytest.mark.django_db
def test_unsubscribe_rustore_token_calls_topics_api(user):
    """Отписка отправляет batch_unsubscribe в топик пользователя."""
    device = RustoreDeviceFactory(user=user)
    topic = f"user-{user.id}"

    with patch(
        "users.rustore_topics.requests.post",
        return_value=topics_response(200, {"message": "success"}),
    ) as post:
        unsubscribe_rustore_token(device.token, topic)

    assert post.call_args.args[0].endswith(f"/topics/{topic}/batch_unsubscribe")
    assert post.call_args.kwargs["json"] == {"push_tokens": [device.token]}


@pytest.mark.django_db
def test_sync_rustore_subscriptions_deactivates_stale_tokens(user):
    """Реконсиляция деактивирует токены, попавшие в errors."""
    good = RustoreDeviceFactory(user=user)
    bad = RustoreDeviceFactory(user=user)
    body = {
        "message": "1 error(s)",
        "errors": [
            {
                "push_token": bad.token,
                "error": {"status": "NOT_FOUND", "message": "token not found"},
            }
        ],
    }

    with patch("users.rustore_topics.requests.post", return_value=topics_response(200, body)):
        result = sync_rustore_subscriptions()

    assert "деактивировано 1" in result
    good.refresh_from_db()
    bad.refresh_from_db()
    assert good.is_subscribed is True
    assert bad.is_active is False


@pytest.mark.django_db
@override_settings(RUSTORE_RECONCILE_ENABLED=False)
def test_sync_rustore_subscriptions_can_be_disabled():
    """При выключенном флаге реконсиляция не делает запросов."""
    with patch("users.rustore_topics.requests.post") as post:
        result = sync_rustore_subscriptions()

    assert "отключена" in result
    post.assert_not_called()


@pytest.mark.django_db
def test_task_update_serializer_rejects_non_completed_status(user):
    bookmark = BookmarkFactory(owner=user)
    task = TaskFactory(bookmark=bookmark, owner=user)

    serializer = TaskUpdateSerializer(
        task,
        data={"status_flag": Task.StatusChoices.IN_PROGRESS},
        partial=True,
    )

    assert serializer.is_valid() is False
    assert "status_flag" in serializer.errors


# =============================================================================
# СБРОС СТАТУСА ПРИ ИЗМЕНЕНИИ НАПОМИНАНИЯ
# =============================================================================


def modal_payload(task, reminder_at):
    """Данные формы модального окна (см. editing-in-modal-window.js)."""
    return {
        "id": task.id,
        "title": task.title,
        "comment": task.comment,
        "reminder_at": reminder_at,
        "periodicity_value": "",
        "periodicity_unit": "none",
    }


@pytest.mark.django_db
def test_changing_reminder_resets_status_to_created(auth_client, user):
    bookmark = BookmarkFactory(owner=user)
    task = TaskFactory(
        bookmark=bookmark,
        owner=user,
        status_flag=Task.StatusChoices.COMPLETED,
    )
    new_reminder = (timezone.now() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")

    response = auth_client.post(
        reverse("daily:task_update"), modal_payload(task, new_reminder)
    )

    assert response.status_code == 200
    assert response.json()["task"]["status"] == Task.StatusChoices.CREATED

    task.refresh_from_db()
    assert task.status_flag == Task.StatusChoices.CREATED
    assert task.status_changed_at is not None
    assert task.reminder_at is not None


@pytest.mark.django_db
def test_removing_reminder_resets_status_to_created(auth_client, user):
    bookmark = BookmarkFactory(owner=user)
    task = TaskFactory(
        bookmark=bookmark,
        owner=user,
        status_flag=Task.StatusChoices.IN_PROGRESS,
        reminder_at=timezone.now() + timedelta(hours=2),
    )

    response = auth_client.post(reverse("daily:task_update"), modal_payload(task, ""))

    assert response.status_code == 200

    task.refresh_from_db()
    assert task.status_flag == Task.StatusChoices.CREATED
    assert task.reminder_at is None
    assert task.periodicity_unit == "none"


@pytest.mark.django_db
def test_saving_without_reminder_change_keeps_status(auth_client, user):
    """Сохранение модалки без правки времени не должно сбрасывать статус."""
    reminder = (timezone.now() + timedelta(hours=3)).replace(second=0, microsecond=0)
    bookmark = BookmarkFactory(owner=user)
    task = TaskFactory(
        bookmark=bookmark,
        owner=user,
        status_flag=Task.StatusChoices.IN_PROGRESS,
        reminder_at=reminder,
    )

    response = auth_client.post(
        reverse("daily:task_update"),
        modal_payload(task, timezone.localtime(reminder).strftime("%Y-%m-%dT%H:%M")),
    )

    assert response.status_code == 200
    task.refresh_from_db()
    assert task.status_flag == Task.StatusChoices.IN_PROGRESS


@pytest.mark.django_db
def test_inline_reminder_change_resets_status_to_created(auth_client, user):
    """Инлайн-календарь шлёт только id и reminder_at (editing-reminder-time.js)."""
    bookmark = BookmarkFactory(owner=user)
    task = TaskFactory(
        bookmark=bookmark,
        owner=user,
        status_flag=Task.StatusChoices.OVERDUE,
    )
    new_reminder = (timezone.now() + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")

    response = auth_client.post(
        reverse("daily:task_update"), {"id": task.id, "reminder_at": new_reminder}
    )

    assert response.status_code == 200
    assert response.json()["task"]["status"] == Task.StatusChoices.CREATED

    task.refresh_from_db()
    assert task.status_flag == Task.StatusChoices.CREATED
    assert task.status_changed_at is not None


@pytest.mark.django_db
def test_inline_reminder_removal_resets_status_to_created(auth_client, user):
    """Очистка инлайн-календаря снимает напоминание, периодичность и статус."""
    bookmark = BookmarkFactory(owner=user)
    task = TaskFactory(
        bookmark=bookmark,
        owner=user,
        status_flag=Task.StatusChoices.IN_PROGRESS,
        reminder_at=timezone.now() + timedelta(hours=2),
        periodicity_value=1,
        periodicity_unit="days",
    )

    response = auth_client.post(
        reverse("daily:task_update"), {"id": task.id, "reminder_at": ""}
    )

    assert response.status_code == 200

    task.refresh_from_db()
    assert task.status_flag == Task.StatusChoices.CREATED
    assert task.reminder_at is None
    assert task.periodicity_unit == "none"
    assert task.periodicity_value is None


@pytest.mark.django_db
def test_inline_title_and_comment_edit_keeps_status(auth_client, user):
    """Инлайн-правка названия и комментария статус не трогает."""
    bookmark = BookmarkFactory(owner=user)
    task = TaskFactory(
        bookmark=bookmark,
        owner=user,
        status_flag=Task.StatusChoices.IN_PROGRESS,
        status_changed_at=timezone.now() - timedelta(days=1),
    )
    changed_at = task.status_changed_at

    auth_client.post(
        reverse("daily:task_update"), {"id": task.id, "title": "Инлайн-название"}
    )
    auth_client.post(
        reverse("daily:task_update"), {"id": task.id, "comment": "Инлайн-комментарий"}
    )

    task.refresh_from_db()
    assert task.title == "Инлайн-название"
    assert task.comment == "Инлайн-комментарий"
    assert task.status_flag == Task.StatusChoices.IN_PROGRESS
    assert task.status_changed_at == changed_at


@pytest.mark.django_db
def test_inline_periodicity_change_keeps_status(auth_client, user):
    """Инлайн-правка периодичности идёт в отдельный View и статус не сбрасывает."""
    bookmark = BookmarkFactory(owner=user)
    task = TaskFactory(
        bookmark=bookmark,
        owner=user,
        status_flag=Task.StatusChoices.IN_PROGRESS,
    )

    response = auth_client.post(
        reverse("daily:update_task_periodicity"),
        {"task_id": task.id, "periodicity_value": 3, "periodicity_unit": "days"},
    )

    assert response.status_code == 200
    task.refresh_from_db()
    assert task.periodicity_unit == "days"
    assert task.periodicity_value == 3
    assert task.status_flag == Task.StatusChoices.IN_PROGRESS


# =============================================================================
# ИЗОЛЯЦИЯ ДАННЫХ ПРИ УДАЛЕНИИ
# =============================================================================


@pytest.mark.django_db
def test_task_delete_removes_only_own_tasks(auth_client, user, other_user):
    own_task = TaskFactory(bookmark=BookmarkFactory(owner=user), owner=user)
    foreign_task = TaskFactory(
        bookmark=BookmarkFactory(owner=other_user), owner=other_user
    )

    response = auth_client.post(
        reverse("daily:task_delete"),
        data=json.dumps({"task_ids": [own_task.id, foreign_task.id]}),
        content_type="application/json",
    )

    assert response.status_code == 200
    assert not Task.objects.filter(pk=own_task.pk).exists()
    assert Task.objects.filter(pk=foreign_task.pk).exists()


# =============================================================================
# КОНВЕЙЕР УВЕДОМЛЕНИЙ (CELERY)
# =============================================================================


@pytest.mark.django_db
def test_reminder_pipeline_enqueues_attempts_without_duplicates(
    django_capture_on_commit_callbacks, user
):
    bookmark = BookmarkFactory(owner=user)
    task = TaskFactory(
        bookmark=bookmark,
        owner=user,
        reminder_at=timezone.now() - timedelta(minutes=1),
    )
    service = ReminderNotificationService()

    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        processed = service._process_new_reminders()

    assert processed == 1
    task.refresh_from_db()
    assert task.status_flag == Task.StatusChoices.IN_PROGRESS
    assert len(callbacks) == 1

    attempt = NotificationAttempt.objects.get(
        task=task, channel=NotificationAttempt.CHANNEL_EMAIL
    )
    assert attempt.status == NotificationAttempt.STATUS_PENDING

    # Повторный запуск не должен создавать вторую попытку доставки.
    with django_capture_on_commit_callbacks(execute=False):
        assert service._process_new_reminders() == 0
    assert NotificationAttempt.objects.filter(task=task).count() == 1


@pytest.mark.django_db
def test_overdue_detection_marks_tasks_overdue(user):
    bookmark = BookmarkFactory(owner=user)
    task = TaskFactory(
        bookmark=bookmark,
        owner=user,
        status_flag=Task.StatusChoices.IN_PROGRESS,
        reminder_at=timezone.now() - timedelta(hours=2),
        periodicity_unit="none",
    )

    overdue_count = ReminderNotificationService()._check_and_set_dynamic_overdue()

    assert overdue_count == 1
    task.refresh_from_db()
    assert task.status_flag == Task.StatusChoices.OVERDUE
    assert task.status_changed_at is not None


@pytest.mark.django_db
def test_check_daily_reminders_task_returns_report(user):
    report = check_daily_reminders()

    assert "Обработка завершена успешно" in report


# =============================================================================
# ПЕРИОДИЧЕСКИЕ НАПОМИНАНИЯ (v1)
# =============================================================================


def make_periodic(user, **kwargs):
    """Периодическая задача с временем в прошлом по умолчанию."""
    bookmark = BookmarkFactory(owner=user)
    defaults = {
        "bookmark": bookmark,
        "owner": user,
        "periodicity_value": 1,
        "periodicity_unit": "hours",
        "reminder_at": timezone.now() - timedelta(minutes=5),
    }
    defaults.update(kwargs)
    return TaskFactory(**defaults)


class PeriodicityHelperTests:
    """Хелперы сдвига периода."""

    def test_is_periodic_requires_value_and_known_unit(self, db, user):
        from daily.services import is_periodic

        task = make_periodic(user, periodicity_value=1, periodicity_unit="days")
        assert is_periodic(task) is True

        task.periodicity_value = None
        assert is_periodic(task) is False

        task.periodicity_value = 0
        assert is_periodic(task) is False

        task.periodicity_value = 1
        task.periodicity_unit = "none"
        assert is_periodic(task) is False

    def test_close_occurrence_shifts_by_grid_not_by_now(self, db, user):
        from daily.services import close_occurrence

        base = timezone.now().replace(second=0, microsecond=0) - timedelta(hours=5)
        task = make_periodic(
            user, periodicity_value=1, periodicity_unit="hours", reminder_at=base
        )
        now = base + timedelta(hours=2, minutes=30)

        assert close_occurrence(task, now) is True
        # Сдвиг по сетке от исходного времени, а не от момента реакции/now.
        assert task.reminder_at == base + timedelta(hours=3)

    def test_close_occurrence_skips_one_time_tasks(self, db, user):
        from daily.services import close_occurrence

        bookmark = BookmarkFactory(owner=user)
        task = TaskFactory(
            bookmark=bookmark,
            owner=user,
            periodicity_unit="none",
            reminder_at=timezone.now() - timedelta(hours=1),
        )
        assert close_occurrence(task, timezone.now()) is False

    def test_close_occurrence_is_idempotent_when_already_shifted(self, db, user):
        from daily.services import close_occurrence

        base = timezone.now() + timedelta(hours=2)
        task = make_periodic(
            user, periodicity_value=1, periodicity_unit="hours", reminder_at=base
        )
        now = timezone.now()

        # Время ещё не наступило — двигать нечего.
        assert close_occurrence(task, now) is False
        assert task.reminder_at == base


class CompleteTaskServiceTests:
    """Сервис complete_task для веба и API."""

    def test_one_time_completion_is_persisted(self, db, user):
        from daily.services import complete_task

        bookmark = BookmarkFactory(owner=user)
        task = TaskFactory(bookmark=bookmark, owner=user, periodicity_unit="none")

        result = complete_task(task)

        task.refresh_from_db()
        assert task.status_flag == Task.StatusChoices.COMPLETED
        assert result["completed"] is True
        assert result["is_periodic"] is False

    def test_periodic_in_progress_completion_shifts_and_returns_to_created(self, db, user):
        from daily.services import complete_task

        base = timezone.now().replace(second=0, microsecond=0) - timedelta(hours=1)
        task = make_periodic(
            user,
            status_flag=Task.StatusChoices.IN_PROGRESS,
            reminder_at=base,
            periodicity_value=1,
            periodicity_unit="hours",
        )

        result = complete_task(task)

        task.refresh_from_db()
        assert task.status_flag == Task.StatusChoices.CREATED
        assert task.status_flag != Task.StatusChoices.COMPLETED
        assert task.reminder_at > timezone.now()
        assert result["is_periodic"] is True
        assert result["completed"] is False
        assert "Цикл завершён" in result["message"]

    def test_periodic_in_created_state_is_noop_with_message(self, db, user):
        from daily.services import complete_task

        future = timezone.now() + timedelta(hours=3)
        task = make_periodic(
            user,
            status_flag=Task.StatusChoices.CREATED,
            reminder_at=future,
            periodicity_value=1,
            periodicity_unit="hours",
        )

        result = complete_task(task)

        task.refresh_from_db()
        assert task.status_flag == Task.StatusChoices.CREATED
        assert task.reminder_at == future
        assert result["changed"] is False
        assert "Время напоминания запланировано на" in result["message"]


class ReminderPipelineTests:
    """Конвейер наступления, отправки и просрочки."""

    def test_new_occurrence_sends_notification_and_sets_in_progress(
        self, django_capture_on_commit_callbacks, user
    ):
        task = make_periodic(user, periodicity_unit="hours")

        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            count = ReminderNotificationService()._process_new_reminders()

        assert count == 1
        task.refresh_from_db()
        assert task.status_flag == Task.StatusChoices.IN_PROGRESS
        assert len(callbacks) == 1
        attempt = NotificationAttempt.objects.get(task=task)
        assert attempt.scheduled_for == task.reminder_at

    def test_status_is_set_even_without_channels(self, user):
        user.email_notifications = False
        user.telegram_notifications = False
        user.save(update_fields=["email_notifications", "telegram_notifications"])
        task = make_periodic(user, periodicity_unit="hours")

        count = ReminderNotificationService()._process_new_reminders()

        assert count == 1
        task.refresh_from_db()
        assert task.status_flag == Task.StatusChoices.IN_PROGRESS
        assert NotificationAttempt.objects.filter(task=task).count() == 0

    def test_no_duplicate_attempts_within_same_occurrence(
        self, django_capture_on_commit_callbacks, user
    ):
        task = make_periodic(user, periodicity_unit="hours")

        with django_capture_on_commit_callbacks(execute=False):
            assert ReminderNotificationService()._process_new_reminders() == 1

        # Повторный прогон: задача уже IN_PROGRESS — не трогаем.
        with django_capture_on_commit_callbacks(execute=False):
            assert ReminderNotificationService()._process_new_reminders() == 0
        assert NotificationAttempt.objects.filter(task=task).count() == 1

    def test_overdue_periodic_task_gets_next_occurrence(self, user):
        base = timezone.now().replace(second=0, microsecond=0) - timedelta(hours=2)
        task = make_periodic(
            user,
            status_flag=Task.StatusChoices.IN_PROGRESS,
            reminder_at=base,
            periodicity_value=1,
            periodicity_unit="hours",
        )

        overdue = ReminderNotificationService()._check_and_set_dynamic_overdue()

        assert overdue == 1
        task.refresh_from_db()
        assert task.status_flag == Task.StatusChoices.OVERDUE
        assert task.reminder_at == base + timedelta(hours=3)

    def test_overdue_periodic_task_with_past_reminder_is_notified_again(
        self, django_capture_on_commit_callbacks, user
    ):
        """Периодическая задача в OVERDUE со сдвинутым в прошлое временем снова шлёт."""
        base = timezone.now().replace(second=0, microsecond=0) - timedelta(hours=4)
        task = make_periodic(
            user,
            status_flag=Task.StatusChoices.OVERDUE,
            reminder_at=base,
            periodicity_value=1,
            periodicity_unit="hours",
        )

        with django_capture_on_commit_callbacks(execute=False):
            count = ReminderNotificationService()._process_new_reminders()

        assert count == 1
        task.refresh_from_db()
        assert task.status_flag == Task.StatusChoices.IN_PROGRESS

    def test_one_time_overdue_task_is_not_notified_again(self, user):
        bookmark = BookmarkFactory(owner=user)
        task = TaskFactory(
            bookmark=bookmark,
            owner=user,
            status_flag=Task.StatusChoices.OVERDUE,
            periodicity_unit="none",
            reminder_at=timezone.now() - timedelta(hours=2),
        )

        count = ReminderNotificationService()._process_new_reminders()

        assert count == 0
        task.refresh_from_db()
        assert task.status_flag == Task.StatusChoices.OVERDUE

    def test_second_occurrence_fires_again(
        self, django_capture_on_commit_callbacks, user
    ):
        base = timezone.now().replace(second=0, microsecond=0) - timedelta(hours=1)
        task = make_periodic(
            user,
            status_flag=Task.StatusChoices.IN_PROGRESS,
            reminder_at=base,
            periodicity_value=1,
            periodicity_unit="hours",
        )

        # Просрочка сдвигает цикл в будущее...
        ReminderNotificationService()._check_and_set_dynamic_overdue()
        task.refresh_from_db()
        assert task.status_flag == Task.StatusChoices.OVERDUE
        assert task.reminder_at > timezone.now()

        # ...а новое наступление (в прошлом) снова отправляет уведомление.
        task.reminder_at = timezone.now() - timedelta(minutes=1)
        task.save(update_fields=["reminder_at"])
        with django_capture_on_commit_callbacks(execute=False):
            count = ReminderNotificationService()._process_new_reminders()
        assert count == 1

    def test_notification_deadline_is_in_local_time(self, user):
        """Дедлайн в уведомлении — в локальном времени, а не в UTC.

        reminder_at хранится как UTC-aware; без timezone.localtime() текст
        уведомления отставал бы на смещение часового пояса (для
        Europe/Moscow — на 3 часа).
        """
        reminder_at = timezone.localtime().replace(second=0, microsecond=0)
        make_periodic(
            user,
            periodicity_unit="hours",
            reminder_at=reminder_at,
        )

        service = ReminderNotificationService()
        captured = {}
        original = service._enqueue_notification

        def spy(**kwargs):
            captured.update(kwargs["delivery_kwargs"])
            return original(**kwargs)

        service._enqueue_notification = spy
        service._process_new_reminders()

        expected = timezone.localtime(reminder_at).strftime("%Y-%m-%d %H:%M")
        assert captured.get("deadline") == expected

    def test_late_occurrence_is_marked_as_missed(self, user):
        """Пропущенное наступление (простой сервера) всегда с пометкой."""
        make_periodic(
            user,
            periodicity_unit="hours",
            reminder_at=timezone.now() - timedelta(hours=6),
        )

        service = ReminderNotificationService()
        captured = {}
        original = service._enqueue_notification

        def spy(**kwargs):
            captured.update(kwargs["delivery_kwargs"])
            return original(**kwargs)

        service._enqueue_notification = spy
        service._process_new_reminders()
        # Таймаут реакции для hours = 5 минут: опоздание в 6 часов — «пропуск».
        assert captured.get("is_late") is True

    def test_on_time_occurrence_is_not_marked_as_missed(self, user):
        make_periodic(
            user,
            periodicity_unit="hours",
            reminder_at=timezone.now() - timedelta(seconds=5),
        )

        service = ReminderNotificationService()
        # Таймаут реакции для hours = 5 минут: опоздание в 5 секунд — не «пропуск».
        captured = {}
        original = service._enqueue_notification

        def spy(**kwargs):
            captured.update(kwargs["delivery_kwargs"])
            return original(**kwargs)

        service._enqueue_notification = spy
        service._process_new_reminders()
        assert captured.get("is_late") is False


class NotificationTaskPayloadTests:
    """Payload уведомлений и пометка «Пропущено»."""

    def test_email_payload_contains_is_late_flag(self, monkeypatch):
        from daily import tasks as tasks_module

        attempt = Mock(attempts=0, status=None, error_message="")

        monkeypatch.setattr(
            tasks_module.NotificationAttempt.objects,
            "get",
            lambda **kwargs: attempt,
        )
        monkeypatch.setattr(tasks_module.settings, "DEFAULT_FROM_EMAIL", "mib.dev@yandex.ru")
        send_mail_mock = Mock(return_value=1)
        monkeypatch.setattr(tasks_module, "send_mail", send_mail_mock)

        tasks_module.send_email_notification.run(
            1, "u@example.com", "Задача", "2026-01-01 10:00", is_late=True
        )

        _, kwargs = send_mail_mock.call_args
        assert kwargs["recipient_list"] == ["u@example.com"]
        assert "Пропущенное напоминание" in kwargs["message"]

    def test_telegram_message_marks_missed_reminder(self, monkeypatch):
        from daily import tasks as tasks_module

        attempt = Mock(attempts=0, status=None, error_message="")

        monkeypatch.setattr(
            tasks_module.NotificationAttempt.objects,
            "get",
            lambda **kwargs: attempt,
        )
        monkeypatch.setattr(tasks_module.settings, "TELEGRAM_BOT_TOKEN", "token")
        post = Mock(return_value=Mock(status_code=200, text="ok"))
        monkeypatch.setattr(tasks_module.requests, "post", post)

        tasks_module.send_telegram_notification.run(
            1, "123", "Задача", "2026-01-01 10:00", is_late=True
        )

        _, kwargs = post.call_args
        assert "Пропущенное напоминание" in kwargs["json"]["text"]

    def test_successful_delivery_clears_error_message_without_null(
        self, monkeypatch, db, user
    ):
        """Успешная доставка пишет error_message="", а не None.

        Поле в БД объявлено NOT NULL (blank=True без null=True), поэтому
        присвоение None валит сохранение IntegrityError, и попытка навсегда
        остаётся pending, хотя сообщение уже отправлено.
        """
        from daily import tasks as tasks_module

        bookmark = BookmarkFactory(owner=user)
        task = TaskFactory(bookmark=bookmark, owner=user)
        attempt = NotificationAttempt.objects.create(
            task=task,
            channel=NotificationAttempt.CHANNEL_TELEGRAM,
            status=NotificationAttempt.STATUS_PENDING,
            error_message="предыдущая ошибка",
        )

        monkeypatch.setattr(tasks_module.settings, "TELEGRAM_BOT_TOKEN", "token")
        monkeypatch.setattr(
            tasks_module.requests,
            "post",
            Mock(return_value=Mock(status_code=200, text="ok")),
        )

        tasks_module.send_telegram_notification.run(
            attempt.id, "123", "Задача", "2026-01-01 10:00"
        )

        attempt.refresh_from_db()
        assert attempt.status == NotificationAttempt.STATUS_SENT
        assert attempt.error_message == ""
        assert attempt.sent_at is not None

    def test_successful_email_delivery_clears_error_message_without_null(
        self, monkeypatch, db, user
    ):
        from daily import tasks as tasks_module

        bookmark = BookmarkFactory(owner=user)
        task = TaskFactory(bookmark=bookmark, owner=user)
        attempt = NotificationAttempt.objects.create(
            task=task,
            channel=NotificationAttempt.CHANNEL_EMAIL,
            status=NotificationAttempt.STATUS_PENDING,
            error_message="предыдущая ошибка",
        )

        monkeypatch.setattr(tasks_module.settings, "DEFAULT_FROM_EMAIL", "mib.dev@yandex.ru")
        monkeypatch.setattr(
            tasks_module,
            "send_mail",
            Mock(return_value=1),
        )

        tasks_module.send_email_notification.run(
            attempt.id, "u@example.com", "Задача", "2026-01-01 10:00"
        )

        attempt.refresh_from_db()
        assert attempt.status == NotificationAttempt.STATUS_SENT
        assert attempt.error_message == ""


class TaskUpdateSerializerTests:
    """Валидации API-сериализатора для периодических задач."""

    def test_past_reminder_at_is_rejected(self, user):
        bookmark = BookmarkFactory(owner=user)
        task = TaskFactory(bookmark=bookmark, owner=user)

        serializer = TaskUpdateSerializer(
            task,
            data={"reminder_at": (timezone.now() - timedelta(hours=1)).isoformat()},
            partial=True,
        )

        assert serializer.is_valid() is False
        assert "reminder_at" in serializer.errors

    def test_periodicity_without_reminder_is_rejected(self, user):
        bookmark = BookmarkFactory(owner=user)
        task = TaskFactory(bookmark=bookmark, owner=user, reminder_at=None)

        serializer = TaskUpdateSerializer(
            task,
            data={"periodicity_value": 2, "periodicity_unit": "days"},
            partial=True,
        )

        assert serializer.is_valid() is False
        assert "reminder_at" in serializer.errors

    def test_changing_reminder_resets_status_to_created(self, user):
        bookmark = BookmarkFactory(owner=user)
        task = TaskFactory(
            bookmark=bookmark,
            owner=user,
            status_flag=Task.StatusChoices.IN_PROGRESS,
        )

        serializer = TaskUpdateSerializer(
            task,
            data={"reminder_at": (timezone.now() + timedelta(days=1)).isoformat()},
            partial=True,
        )

        assert serializer.is_valid() is True
        assert serializer.validated_data["status_flag"] == Task.StatusChoices.CREATED


class UpdateTaskStatusViewTests:
    """Веб-эндпоинт инлайн-статуса для периодических задач."""

    def test_periodic_task_returns_created_with_next_reminder(self, auth_client, user):
        base = timezone.now().replace(second=0, microsecond=0) - timedelta(hours=1)
        task = make_periodic(
            user,
            status_flag=Task.StatusChoices.IN_PROGRESS,
            reminder_at=base,
            periodicity_value=1,
            periodicity_unit="hours",
        )

        response = auth_client.post(
            reverse("daily:update_task_status"),
            {"task_id": task.id, "status_flag": Task.StatusChoices.COMPLETED},
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["status"] == Task.StatusChoices.CREATED
        assert payload["is_periodic"] is True
        assert payload["reminder_at"] is not None

        task.refresh_from_db()
        assert task.status_flag == Task.StatusChoices.CREATED

    def test_one_time_task_is_marked_completed(self, auth_client, user):
        bookmark = BookmarkFactory(owner=user)
        task = TaskFactory(bookmark=bookmark, owner=user, periodicity_unit="none")

        response = auth_client.post(
            reverse("daily:update_task_status"),
            {"task_id": task.id, "status_flag": Task.StatusChoices.COMPLETED},
        )

        assert response.status_code == 200
        assert response.json()["status"] == Task.StatusChoices.COMPLETED
        task.refresh_from_db()
        assert task.status_flag == Task.StatusChoices.COMPLETED
