"""Обнуление каналов v3 при переходе на конверт v4."""

from django.db import migrations


def reset_v3_channels(apps, schema_editor):
    """Снимает флаг и очищает коды/подтверждения старой схемы."""
    CustomUser = apps.get_model("users", "CustomUser")
    CustomUser.objects.update(
        fcm_notifications=False,
        push_activation_code=None,
        push_confirmed_at=None,
    )


class Migration(migrations.Migration):
    """Миграция обнуления каналов v3."""

    dependencies = [
        ("users", "0010_identitynonce_pushchannelrequest"),
    ]

    operations = [
        migrations.RunPython(reset_v3_channels, migrations.RunPython.noop),
    ]
