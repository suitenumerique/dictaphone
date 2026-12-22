"""Tests for delete_original_file_data management command."""

from datetime import timedelta
from io import BytesIO, StringIO
from unittest.mock import patch

from django.core.files.storage import default_storage
from django.core.management import call_command
from django.utils import timezone

import pytest
from lasuite.future.logging.audit.testing import capture_audit, find_events

from core import factories, models
from core.tasks.file import process_original_file_data_deletion

pytestmark = pytest.mark.django_db


@pytest.mark.django_db(transaction=True)
def test_delete_original_files_data_success(settings):
    """Command should mark pending and delete only files past grace period."""
    settings.ORIGINAL_FILE_DATA_DELETE_AFTER_DAYS = 10
    settings.ORIGINAL_FILE_DATA_DELETE_AFTER_GRACE_PERIOD_DAYS = 2
    now = timezone.now()

    recent_file = factories.FileFactory(with_audio=True, upload_bytes=b"recent")
    pending_file = factories.FileFactory(with_audio=True, upload_bytes=b"pending")
    delete_file = factories.FileFactory(with_audio=True, upload_bytes=b"delete")
    delete_file_audio_key = delete_file.audio_object.key
    default_storage.save(delete_file_audio_key, BytesIO(b"extracted delete"))

    for file, age in (
        (recent_file, 9),
        (pending_file, 11),
        (delete_file, 13),
    ):
        models.File.objects.filter(pk=file.pk).update(
            created_at=now - timedelta(days=age),
            original_file_data_delete_at=now - timedelta(days=age - 10),
            original_file_data_delete_at_with_grace_period=now
            - timedelta(days=age - 12),
        )

    out = StringIO()
    with (
        capture_audit() as events,
        patch.object(
            process_original_file_data_deletion,
            "delay",
            side_effect=process_original_file_data_deletion,
        ),
    ):
        call_command("delete_original_files_data", stdout=out)

    [schedule] = find_events(events, "file.purge.schedule")
    [run] = find_events(events, "management.command")
    assert (
        schedule["message"]
        == f"Original data for file {delete_file.pk} queued for deletion."
    )
    assert schedule["entity"]["target"]["id"] == str(delete_file.pk)
    assert schedule["user"]["target"]["id"] == str(delete_file.creator_id)
    assert (
        schedule["lasuite"]["details"]["run_id"] == run["lasuite"]["details"]["run_id"]
    )
    owners_by_file = {
        event["entity"]["target"]["id"]: event["user"]["target"]["id"]
        for event in find_events(events, "file.retention.pending")
    }
    assert owners_by_file == {
        str(file.pk): str(file.creator_id) for file in (pending_file, delete_file)
    }

    recent_file.refresh_from_db()
    pending_file.refresh_from_db()
    delete_file.refresh_from_db()

    assert (
        out.getvalue().strip()
        == "Marked 2 file(s) pending original data deletion, queued deletion for 1 file(s)."
    )
    assert recent_file.lifecycle_state == models.FileLifecycleStateChoices.ACTIVE
    assert pending_file.lifecycle_state == (
        models.FileLifecycleStateChoices.PENDING_ORIGINAL_DATA_DELETION
    )
    assert delete_file.lifecycle_state == (
        models.FileLifecycleStateChoices.ORIGINAL_DATA_DELETED
    )

    assert default_storage.exists(recent_file.original_object.key)
    assert default_storage.exists(pending_file.original_object.key)
    assert not default_storage.exists(delete_file.original_object.key)
    assert not default_storage.exists(delete_file_audio_key)


@pytest.mark.django_db(transaction=True)
def test_delete_original_files_data_ignores_hard_deleted_files(settings):
    """Hard-deleted files should not be touched by the command."""
    settings.ORIGINAL_FILE_DATA_DELETE_AFTER_DAYS = 10
    settings.ORIGINAL_FILE_DATA_DELETE_AFTER_GRACE_PERIOD_DAYS = 2
    now = timezone.now()

    file = factories.FileFactory(with_audio=True, upload_bytes=b"hard-deleted")
    file.soft_delete()
    file.hard_delete()
    models.File.objects.filter(pk=file.pk).update(created_at=now - timedelta(days=20))

    out = StringIO()
    with patch(
        "core.management.commands.delete_original_files_data.process_original_file_data_deletion.delay",  # pylint:disable=line-too-long
        side_effect=process_original_file_data_deletion,
    ) as mock_delay:
        call_command("delete_original_files_data", stdout=out)

    file.refresh_from_db()
    assert file.lifecycle_state == models.FileLifecycleStateChoices.ACTIVE
    assert mock_delay.call_count == 0
    assert out.getvalue().strip().endswith("queued deletion for 0 file(s).")


def test_delete_original_files_data_audits_failed_enqueue():
    """Keep the affected file visible when the broker rejects scheduling."""
    file = factories.FileFactory()
    expired = timezone.now() - timedelta(days=1)
    models.File.objects.filter(pk=file.pk).update(
        original_file_data_delete_at=expired,
        original_file_data_delete_at_with_grace_period=expired,
    )
    with (
        capture_audit() as events,
        patch.object(
            process_original_file_data_deletion,
            "delay",
            side_effect=OSError("private broker details"),
        ),
        pytest.raises(OSError),
    ):
        call_command("delete_original_files_data")
    [schedule] = find_events(events, "file.purge.schedule")
    [run] = find_events(events, "management.command")
    assert schedule["entity"]["target"]["id"] == str(file.pk)
    assert schedule["event"]["outcome"] == "failure"
    assert schedule["error"] == {"type": "OSError"}
    assert run["lasuite"]["details"]["queued"] == 0
    assert "private broker details" not in str(events)
