"""Регистрация периодического обновления кэша доверия Identity Service."""

from django.db import migrations

TASK_NAME = "Identity Service — обновление доверия"
TASK_PATH = "daily.tasks.refresh_identity_trust"


def create_periodic_task(apps, schema_editor):
    """Создаёт PeriodicTask с интервалом 1 час, если его ещё нет."""
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    IntervalSchedule = apps.get_model("django_celery_beat", "IntervalSchedule")

    schedule, _ = IntervalSchedule.objects.get_or_create(every=1, period="hours")
    PeriodicTask.objects.get_or_create(
        name=TASK_NAME,
        defaults={"task": TASK_PATH, "interval": schedule, "enabled": True},
    )


def remove_periodic_task(apps, schema_editor):
    """Удаляет PeriodicTask при откате миграции."""
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    PeriodicTask.objects.filter(name=TASK_NAME, task=TASK_PATH).delete()


class Migration(migrations.Migration):
    """Миграция данных для Celery Beat."""

    dependencies = [
        ("django_celery_beat", "0019_alter_periodictasks_options"),
        ("daily", "0020_remove_rustore_reconcile_periodic_task"),
    ]

    operations = [
        migrations.RunPython(create_periodic_task, remove_periodic_task),
    ]
