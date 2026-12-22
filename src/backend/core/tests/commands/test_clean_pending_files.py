"""Tests for the clean_pending_files management command."""

from datetime import timedelta
from io import BytesIO
from unittest.mock import patch

from django.core.files.storage import default_storage
from django.core.management import call_command
from django.utils import timezone

import pytest
from lasuite.future.logging.audit.testing import capture_audit, find_events

from core import factories, models

pytestmark = pytest.mark.django_db


def test_clean_pending_files_no_stale_files():
    """Nothing happens when there are no stale pending files."""
    call_command("clean_pending_files")


def test_clean_pending_files_records_which_file_failed():
    """Audit the affected file and the exception class when cleanup raises."""
    file = factories.FileFactory()
    models.File.objects.filter(pk=file.pk).update(
        created_at=timezone.now() - timedelta(hours=49),
        upload_state=models.FileUploadStateChoices.PENDING,
    )
    with (
        capture_audit() as events,
        patch(
            "core.management.commands.clean_pending_files.process_file_deletion",
            side_effect=OSError("private storage error"),
        ),
        pytest.raises(OSError),
    ):
        call_command("clean_pending_files")
    [cleanup] = find_events(events, "file.pending.cleanup")
    [run] = find_events(events, "management.command")
    assert cleanup["entity"]["target"]["id"] == str(file.pk)
    assert cleanup["user"]["target"]["id"] == str(file.creator_id)
    assert cleanup["event"]["outcome"] == "failure"
    assert cleanup["error"] == {"type": "OSError"}
    assert (
        cleanup["lasuite"]["details"]["run_id"] == run["lasuite"]["details"]["run_id"]
    )
    assert "private storage error" not in str(events)


def test_clean_pending_files_recent_pending_not_deleted():
    """Recent pending files (within threshold) should not be deleted."""
    file = factories.FileFactory(
        with_audio=True,
        update_upload_state=models.FileUploadStateChoices.PENDING,
        upload_bytes=b"hello",
    )

    call_command("clean_pending_files")

    file.refresh_from_db()
    assert file.deleted_at is None
    assert default_storage.exists(file.original_object.key)


@pytest.mark.django_db(transaction=True)
def test_clean_pending_files_old_pending_deleted():
    """Pending files older than the threshold should be deleted."""
    old_date = timezone.now() - timedelta(hours=49)
    file = factories.FileFactory(
        with_audio=True,
        update_upload_state=models.FileUploadStateChoices.PENDING,
        upload_bytes=b"hello",
    )
    assert default_storage.exists(file.original_object.key)
    file_audio_key = file.audio_object.key
    default_storage.save(file_audio_key, BytesIO(b"extracted audio"))
    models.File.objects.filter(pk=file.pk).update(created_at=old_date)

    call_command("clean_pending_files")

    assert not models.File.objects.filter(pk=file.pk).exists()
    assert not default_storage.exists(file.original_object.key)
    assert not default_storage.exists(file_audio_key)


def test_clean_pending_files_old_non_pending_not_deleted():
    """Old files that are not pending should not be deleted."""
    old_date = timezone.now() - timedelta(hours=49)
    file = factories.FileFactory(
        with_audio=True,
        update_upload_state=models.FileUploadStateChoices.READY,
    )
    models.File.objects.filter(pk=file.pk).update(created_at=old_date)
    file_audio_key = file.audio_object.key
    default_storage.save(file_audio_key, BytesIO(b"extracted audio"))

    call_command("clean_pending_files")

    file.refresh_from_db()
    assert file.deleted_at is None
    assert file.hard_deleted_at is None
    assert default_storage.exists(file_audio_key)


@pytest.mark.django_db(transaction=True)
def test_clean_pending_files_custom_hours():
    """The --hours argument controls the age threshold."""
    old_date = timezone.now() - timedelta(hours=10)
    file = factories.FileFactory(
        with_audio=True,
        update_upload_state=models.FileUploadStateChoices.PENDING,
        upload_bytes=b"hello",
    )
    models.File.objects.filter(pk=file.pk).update(created_at=old_date)

    # Default 48h threshold -> file not deleted
    call_command("clean_pending_files")

    file.refresh_from_db()
    assert file.deleted_at is None
    assert default_storage.exists(file.original_object.key)

    # 8h threshold -> file deleted
    file_audio_key = file.audio_object.key
    call_command("clean_pending_files", "--hours=8")

    assert not models.File.objects.filter(pk=file.pk).exists()
    assert not default_storage.exists(file.original_object.key)
    assert not default_storage.exists(file_audio_key)
