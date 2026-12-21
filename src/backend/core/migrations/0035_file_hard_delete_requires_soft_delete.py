"""Repair invalid deletion timestamps and enforce their dependency."""

from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps


def repair_deletion_timestamps(
    apps: StateApps, schema_editor: BaseDatabaseSchemaEditor
) -> None:
    """Keep the recorded intent to purge files whose soft-delete timestamp was lost."""
    file_model = apps.get_model("core", "File")
    # Storage cleanup may already have run. Preserve the hard-deletion marker
    # and reuse its timestamp so the scheduled purge can finish removing the row.
    file_model.objects.using(schema_editor.connection.alias).filter(
        hard_deleted_at__isnull=False, deleted_at__isnull=True
    ).update(deleted_at=models.F("hard_deleted_at"))


class Migration(migrations.Migration):
    dependencies = [("core", "0034_transcription_prompts")]

    operations = [
        migrations.RunPython(repair_deletion_timestamps, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="file",
            constraint=models.CheckConstraint(
                condition=models.Q(hard_deleted_at__isnull=True)
                | models.Q(deleted_at__isnull=False),
                name="file_hard_delete_requires_soft_delete",
            ),
        ),
    ]
