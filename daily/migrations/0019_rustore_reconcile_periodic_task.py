"""Регистрация ежедневной реконсиляции подписок RuStore в Celery Beat.

В проекте используется ``django_celery_beat.schedulers:DatabaseScheduler``,
поэтому расписание должно лежать в БД, а не в ``CELERY_BEAT_SCHEDULE``.
"""

from django.db import migrations

TASK_NAME = "RuStore Push — реконсиляция подписок"
TASK_PATH = "daily.tasks.sync_rustore_subscriptions"


def create_periodic_task(apps, schema_editor):
    """Создаёт PeriodicTask с интервалом 1 день, если его ещё нет."""
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    IntervalSchedule = apps.get_model("django_celery_beat", "IntervalSchedule")

    # Историческая модель из StateApps не несёт констант classes, поэтому
    # используем строковое значение PeriodChoices.DAYS.
    schedule, _ = IntervalSchedule.objects.get_or_create(
        every=1,
        period="days",
    )
    PeriodicTask.objects.get_or_create(
        name=TASK_NAME,
        defaults={
            "task": TASK_PATH,
            "interval": schedule,
            "enabled": True,
        },
    )


def remove_periodic_task(apps, schema_editor):
    """Удаляет PeriodicTask при откате миграции."""
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    PeriodicTask.objects.filter(name=TASK_NAME, task=TASK_PATH).delete()


class Migration(migrations.Migration):
    """Миграция данных для Celery Beat."""

    dependencies = [
        ("django_celery_beat", "0019_alter_periodictasks_options"),
        ("daily", "0018_alter_notificationattempt_channel"),
    ]

    operations = [
        migrations.RunPython(create_periodic_task, remove_periodic_task),
    ]
