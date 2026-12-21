"""Regression tests for file deletion state transitions."""

from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

import pytest

from core import factories, models

pytestmark = pytest.mark.django_db


def test_restore_rejects_file_hard_deleted_since_it_was_read():
    """A restore holding an old copy cannot clear a hard-deleted file's timestamp."""
    file = factories.FileFactory()
    file.soft_delete()
    stale_file = models.File.objects.get(pk=file.pk)
    file.hard_delete()

    with pytest.raises(ValidationError) as error:
        stale_file.restore()

    assert error.value.error_dict["deleted_at"][0].code == "item_restore_hard_deleted"
    stale_file.refresh_from_db()
    assert stale_file.deleted_at == file.deleted_at
    assert stale_file.hard_deleted_at == file.hard_deleted_at


def test_hard_delete_rejects_file_restored_since_it_was_read():
    """A permanent delete holding an old copy cannot mark a restored file."""
    file = factories.FileFactory()
    file.soft_delete()
    stale_file = models.File.objects.get(pk=file.pk)
    file.restore()

    with pytest.raises(ValidationError) as error:
        stale_file.hard_delete()

    assert (
        error.value.error_dict["hard_deleted_at"][0].code
        == "file_hard_delete_should_soft_delete_first"
    )
    stale_file.refresh_from_db()
    assert stale_file.deleted_at is None
    assert stale_file.hard_deleted_at is None


def test_database_rejects_hard_delete_without_soft_delete():
    """Direct writes must preserve the deletion timestamp dependency."""
    file = factories.FileFactory()

    with (
        pytest.raises(IntegrityError, match="file_hard_delete_requires_soft_delete"),
        transaction.atomic(),
    ):
        models.File.objects.filter(pk=file.pk).update(hard_deleted_at=timezone.now())


@pytest.mark.django_db(transaction=True)
def test_deletion_migration_repairs_file_marked_for_purge():
    """Upgrade an inconsistent file so the existing purge path can remove it."""
    file = factories.FileFactory()
    hard_deleted_at = timezone.now()
    target = ("core", "0035_file_hard_delete_requires_soft_delete")
    MigrationExecutor(connection).migrate([("core", "0034_transcription_prompts")])

    try:
        models.File.objects.filter(pk=file.pk).update(hard_deleted_at=hard_deleted_at)
        MigrationExecutor(connection).migrate([target])

        file.refresh_from_db()
        assert file.deleted_at == file.hard_deleted_at == hard_deleted_at
    finally:
        # Restore the schema for later tests even if an upgrade assertion fails.
        models.File.objects.filter(pk=file.pk, deleted_at__isnull=True).update(
            hard_deleted_at=None
        )
        MigrationExecutor(connection).migrate([target])
