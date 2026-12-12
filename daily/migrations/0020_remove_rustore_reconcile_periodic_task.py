"""Удаление PeriodicTask реконсиляции подписок RuStore из Celery Beat.

Схема QR-активации не подписывает токены на сервере, поэтому ежедневная
реконсиляция больше не нужна. Расписание лежит в БД (DatabaseScheduler).
"""

from django.db import migrations

TASK_NAME = "RuStore Push — реконсиляция подписок"
TASK_PATH = "daily.tasks.sync_rustore_subscriptions"


def remove_periodic_task(apps, schema_editor):
    """Удаляет обновлённую PeriodicTask из базы расписания."""
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    PeriodicTask.objects.filter(name=TASK_NAME, task=TASK_PATH).delete()


def restore_periodic_task(apps, schema_editor):
    """Восстанавливает PeriodicTask при откате миграции."""
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    IntervalSchedule = apps.get_model("django_celery_beat", "IntervalSchedule")
    schedule, _ = IntervalSchedule.objects.get_or_create(every=1, period="days")
    PeriodicTask.objects.get_or_create(
        name=TASK_NAME,
        defaults={"task": TASK_PATH, "interval": schedule, "enabled": True},
    )


class Migration(migrations.Migration):
    """Миграция данных для Celery Beat."""

    dependencies = [
        ("django_celery_beat", "0019_alter_periodictasks_options"),
        ("daily", "0019_rustore_reconcile_periodic_task"),
    ]

    operations = [
        migrations.RunPython(remove_periodic_task, restore_periodic_task),
    ]
