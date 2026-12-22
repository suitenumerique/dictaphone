"""Attempt history, worker API, concurrency, migration, and storage cleanup."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from importlib import import_module
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.conf import settings as django_settings
from django.core.management import call_command
from django.db import connection, connections
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

import pytest
import requests
from lasuite.future.logging.audit.testing import capture_audit, find_events
from rest_framework.test import APIClient

from core import factories, models
from core.audio_jobs import start_audio_extraction
from core.storage import get_storage_for_object
from core.tasks.file import (
    call_transcribe_service,
    process_file_deletion,
    process_original_file_data_deletion,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def worker_settings(settings):
    """Each worker has a distinct token; leases and retries are deterministic."""
    settings.AUDIO_EXTRACTOR_TRANSCODING_TOKEN = (
        "test-transcoding-token-at-least-32-chars"
    )
    settings.AUDIO_EXTRACTOR_VALIDATION_TOKEN = (
        "test-validation-token-at-least-32-chars"
    )
    settings.AUDIO_JOB_TIMEOUT_SECONDS = 120
    settings.AUDIO_JOB_MAX_RETRIES = 3


def worker(mode="transcoding"):
    """Authenticate a worker without a user session."""
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer test-{mode}-token-at-least-32-chars")
    return client


def ready_file(**kwargs):
    """Build an uploaded file eligible for processing."""
    return factories.FileFactory(
        upload_bytes=b"source",
        update_upload_state=models.FileUploadStateChoices.READY,
        **kwargs,
    )


def poll(mode="transcoding"):
    """Poll one queue through its token-authenticated endpoint."""
    return worker(mode).get(
        f"/api/internal/{django_settings.API_VERSION}/audio-jobs/{mode}/next"
    )


def complete(job, outcome="success", **kwargs):
    """Report a completion through the actual worker API."""
    return worker(job.mode).post(
        f"/api/internal/{django_settings.API_VERSION}/audio-jobs/{job.mode}/complete",
        {"id": str(job.id), "status": outcome, **kwargs},
        format="json",
    )


def finish_transcoding(file):
    """Upload an attempt's output and report it to schedule validation."""
    assert poll().status_code == 200
    job = file.latest_audio_job
    get_storage_for_object(file.original_object).save(
        job.output_object.key, BytesIO(b"audio")
    )
    assert complete(job, duration_seconds=12.5).status_code == 200
    return job


@pytest.mark.parametrize("mode", ["transcoding", "validation"])
def test_worker_auth_requires_matching_bearer_token(mode, settings):
    """User sessions, raw tokens, other modes, and empty secrets cannot authenticate."""
    client = APIClient()
    url = f"/api/internal/{django_settings.API_VERSION}/audio-jobs/{mode}/next"
    assert client.get(url).status_code == 401
    client.force_login(factories.UserFactory())
    assert client.get(url).status_code == 401
    other = "validation" if mode == "transcoding" else "transcoding"
    assert worker(other).get(url).status_code == 401
    client.credentials(HTTP_AUTHORIZATION=f"test-{mode}-token-at-least-32-chars")
    assert client.get(url).status_code == 401
    setattr(settings, f"AUDIO_EXTRACTOR_{mode.upper()}_TOKEN", "")
    assert worker(mode).get(url).status_code == 401


def test_poll_claims_once_and_signed_urls_match_lease(settings):
    """The API contract signs this attempt's input and unique destination."""
    file = ready_file()
    job = start_audio_extraction(file.id)
    assert job.started_at is None
    with capture_audit() as events:
        response = poll()
        assert poll().status_code == 204
    assert response.status_code == 200
    [event] = find_events(events, "file.audio_job.claim")
    assert event["lasuite"]["details"]["audio_job_id"] == str(job.pk)
    assert event["entity"]["target"]["id"] == str(file.pk)
    assert event["user"]["target"]["id"] == str(file.creator_id)
    assert event["lasuite"]["user_target"]["sub"] == file.creator.sub
    assert response.data["source_url"] not in str(event)
    assert set(response.data) == {
        "id",
        "job_kind",
        "expires_at",
        "source_url",
        "destination_url",
        "destination_headers",
        "audit_context",
    }
    assert response.data["audit_context"]["actor"] == {
        "id": str(file.creator_id),
        "sub": file.creator.sub,
    }
    assert response.data["audit_context"]["target"]["id"] == str(file.id)
    assert set(response.data["audit_context"]) == {"actor", "target"}
    assert response.data["id"] == str(job.id)
    assert response.data["job_kind"] == "transcoding"
    for name in ("source_url", "destination_url"):
        assert parse_qs(urlsplit(response.data[name]).query)["X-Amz-Expires"] == ["120"]
    assert file.original_object.key in response.data["source_url"]
    assert job.output_object.key in response.data["destination_url"]
    job.refresh_from_db()
    assert response.data["expires_at"] == job.expires_at.isoformat()
    assert job.created_at <= job.started_at
    assert job.expires_at - job.started_at == timedelta(
        seconds=settings.AUDIO_JOB_TIMEOUT_SECONDS
    )
    assert poll("validation").status_code == 204


def test_signed_worker_urls_can_download_and_upload():
    """The issued URLs work with the extractor's GET and PUT contract."""
    file = ready_file()
    start_audio_extraction(file.id)
    data = poll().data
    source = requests.get(data["source_url"], timeout=10)
    assert source.status_code == 200
    assert source.content == b"source"
    uploaded = requests.put(
        data["destination_url"],
        data=b"derived",
        headers=data["destination_headers"],
        timeout=10,
    )
    assert uploaded.status_code == 200
    overwrite = requests.put(
        data["destination_url"],
        data=b"replacement",
        headers=data["destination_headers"],
        timeout=10,
    )
    assert overwrite.status_code == 412
    job = file.latest_audio_job
    assert complete(job, duration_seconds=10).status_code == 200


def test_validation_schedules_transcription_once(
    django_capture_on_commit_callbacks, caplog
):
    """Only independent validation success publishes duration and a transcription intent."""
    file = ready_file(duration_seconds=999, participant_count=3)
    start_audio_extraction(file.id)
    with (
        patch("core.tasks.file.call_transcribe_service.delay") as transcribe,
        patch("core.audio_jobs.analytics.capture_event") as capture,
    ):
        transcoding = finish_transcoding(file)
        transcribe.assert_not_called()
        assert not file.ai_jobs.exists()
        file.refresh_from_db()
        assert file.duration_seconds == 999
        response = poll("validation")
        assert response.status_code == 200
        assert set(response.data) == {
            "id",
            "job_kind",
            "expires_at",
            "source_url",
            "audit_context",
        }
        assert response.data["audit_context"]["actor"]["id"] == str(file.creator_id)
        assert response.data["audit_context"]["target"]["id"] == str(file.pk)
        assert transcoding.output_object.key in response.data["source_url"]
        validation = file.latest_audio_job
        assert not file.ai_jobs.exists()
        with (
            capture_audit() as events,
            django_capture_on_commit_callbacks(execute=True),
        ):
            assert complete(validation).status_code == 200
        [completion] = find_events(events, "file.audio_job.complete")
        assert completion["event"]["outcome"] == "success"
        assert completion["entity"]["target"]["id"] == str(file.pk)
        assert completion["lasuite"]["details"] == {
            "audio_job_id": str(validation.pk),
            "reported_status": "success",
            "mode": "validation",
        }
        with django_capture_on_commit_callbacks(execute=True):
            assert complete(validation).status_code == 200
        transcribe.assert_called_once()
        capture.assert_called_once()
        assert capture.call_args.kwargs["properties"]["audio_duration_seconds"] == 12.5
        assert capture.call_args.kwargs["properties"]["preprocessing_time_seconds"] >= 0
    file.refresh_from_db()
    assert file.duration_seconds == 12.5
    assert (
        file.audio_extraction_state
        == models.FileAudioExtractionStateChoices.EXTRACTION_DONE
    )
    ai_job = file.ai_jobs.get()
    assert ai_job.validated_audio_job_id == validation.id
    assert ai_job.participant_count == 3
    assert validation.source_job_id == transcoding.id
    assert "Suspicious audio duration difference" in caplog.text
    client = APIClient()
    client.force_login(file.creator)
    assert (
        client.get(f"/api/v1.0/files/{file.id}/").data["audio_extraction_state"]
        == "extraction_done"
    )


@pytest.mark.parametrize("used_seconds,allowed", [(0, True), (3600, False)])
@patch("core.tasks.file.session.post")
def test_upload_ended_audio_quota(
    post, settings, django_capture_on_commit_callbacks, used_seconds, allowed
):
    """Uploaded audio is checked after validation, just before AI submission."""
    settings.RATE_LIMIT_AI_TRANSCRIPTION_AUDIO_HOURS_PER_24H = 1
    settings.FILE_UPLOAD_APPLY_RESTRICTIONS = False
    file = factories.FileFactory(filename="recording.ogg", duration_seconds=999)
    get_storage_for_object(file.original_object).save(
        file.temporary_upload_object.key, BytesIO(b"source")
    )
    factories.TranscriptionUsageFactory(
        user=file.creator,
        submitted_at=timezone.now(),
        duration_seconds=used_seconds,
    )
    post.return_value.headers = {}
    post.return_value.iter_content.return_value = [
        json.dumps({"job_id": "quota-upload"}).encode()
    ]
    client = APIClient()
    client.force_login(file.creator)

    assert client.post(f"/api/v1.0/files/{file.pk}/upload-ended/").status_code == 200
    post.assert_not_called()
    finish_transcoding(file)
    assert poll("validation").status_code == 200
    validation = file.latest_audio_job
    with patch(
        "core.tasks.file.call_transcribe_service.delay",
        side_effect=call_transcribe_service,
    ):
        with django_capture_on_commit_callbacks(execute=True):
            assert complete(validation).status_code == 200

    job = file.ai_jobs.get()
    assert job.status == ("pending" if allowed else "failed")
    assert job.failure_reason == (
        "" if allowed else "RATE_LIMIT_TRANSCRIPTION_EXCEEDED"
    )
    assert (
        models.TranscriptionUsage.objects.filter(ai_job_id=job.pk).exists() == allowed
    )
    if allowed:
        assert (
            models.TranscriptionUsage.objects.get(ai_job_id=job.pk).duration_seconds
            == 12.5
        )
    assert post.call_count == int(allowed)
    returned_job = client.get(f"/api/v1.0/files/{file.pk}/").json()["ai_jobs"][0]
    assert returned_job["failure_reason"] == job.failure_reason


@pytest.mark.parametrize("reuse_intent", [True, False])
def test_validation_reuses_newest_unlinked_transcript_intent(
    reuse_intent, django_capture_on_commit_callbacks
):
    """Reuse the latest intent's language and leave ineligible jobs untouched."""
    file = ready_file(language="fr")
    start_audio_extraction(file.id)
    finish_transcoding(file)
    assert poll("validation").status_code == 200
    validation = file.latest_audio_job
    defaults = {
        "file": file,
        "type": "transcript",
        "status": "pending",
        "remote_job_id": None,
    }
    intents = (
        [factories.AiFileJobFactory(**defaults, language="en") for _ in range(2)]
        if reuse_intent
        else []
    )
    excluded = [
        factories.AiFileJobFactory(**defaults, validated_audio_job=validation),
        factories.AiFileJobFactory(**{**defaults, "remote_job_id": "submitted"}),
        factories.AiFileJobFactory(**{**defaults, "status": "success"}),
        factories.AiFileJobFactory(**{**defaults, "status": "failed"}),
        factories.AiFileJobFactory(**{**defaults, "type": "summary"}),
        factories.AiFileJobFactory(**{**defaults, "file": ready_file()}),
    ]
    before = list(models.AiFileJob.objects.order_by("id").values())
    with patch("core.tasks.file.call_transcribe_service.delay") as transcribe:
        with django_capture_on_commit_callbacks(execute=True):
            assert complete(validation).status_code == 200
        job = file.ai_jobs.order_by("-created_at", "-id").first()
        if reuse_intent:
            job = intents[-1]
            job.refresh_from_db()
            assert models.AiFileJob.objects.count() == len(before)
            intents[0].refresh_from_db()
            assert intents[0].validated_audio_job_id is None
        else:
            assert models.AiFileJob.objects.count() == len(before) + 1
        assert job.validated_audio_job_id == validation.id
        transcribe.assert_called_once_with(job.id)
        assert job.language == ("en" if reuse_intent else "fr")
    excluded_ids = [job.pk for job in excluded]
    assert list(
        models.AiFileJob.objects.filter(pk__in=excluded_ids).order_by("id").values()
    ) == [job for job in before if job["id"] in excluded_ids]


@pytest.mark.parametrize("mode", ["transcoding", "validation"])
def test_failure_retry_limit_preserves_all_attempts(mode):
    """Each stage has three retries and failures never overwrite previous rows/keys."""
    file = ready_file()
    initial = start_audio_extraction(file.id)
    if mode == "validation":
        finish_transcoding(file)
        initial = file.latest_audio_job
    for attempt in range(4):
        assert poll(mode).status_code == 200
        job = file.latest_audio_job
        assert job.attempt_number == attempt
        assert (
            complete(
                job,
                "failure",
                error="cannot process",
                metadata={"download_seconds": 1.2},
            ).status_code
            == 200
        )
        job.refresh_from_db()
        assert job.status == models.AudioJobStatusChoices.FAILED
        assert job.completed_at is not None
        assert complete(job, "failure", error="cannot process").status_code == 200
        if mode == "transcoding":
            assert job.output_object.state == models.ObjectStorageObject.State.DELETING
    assert poll(mode).status_code == 204
    jobs = list(file.audio_jobs.filter(mode=mode))
    assert len(jobs) == 4
    assert jobs[0].id == initial.id
    assert [job.attempt_number for job in jobs] == [0, 1, 2, 3]
    assert [job.retry_of_id for job in jobs[1:]] == [job.id for job in jobs[:-1]]
    if mode == "transcoding":
        assert len({job.output_object.key for job in jobs}) == 4
    else:
        assert len({job.source_job_id for job in jobs}) == 1
    assert file.audio_extraction_state == "audio_extraction_failed"
    assert not file.ai_jobs.exists()


def test_failure_analytics_and_zero_retry_configuration(
    settings, django_capture_on_commit_callbacks
):
    """No retries means one terminal attempt, with sanitized failure analytics."""
    settings.AUDIO_JOB_MAX_RETRIES = 0
    file = ready_file()
    job = start_audio_extraction(file.pk)
    intent = factories.AiFileJobFactory(
        file=file, type="transcript", status="pending", remote_job_id=None
    )
    poll()
    with patch("core.audio_jobs.analytics.capture_event") as capture:
        with django_capture_on_commit_callbacks(execute=True):
            assert (
                complete(
                    job,
                    "failure",
                    error="Failed https://storage.test/audio?signature=secret",
                ).status_code
                == 200
            )
        assert capture.call_args.kwargs["properties"]["retryable"] is False
        assert (
            capture.call_args.kwargs["properties"]["error_message"]
            == "Failed https://storage.test/audio?[redacted]"
        )
    job.refresh_from_db()
    assert job.error == "Failed https://storage.test/audio?[redacted]"
    intent.refresh_from_db()
    assert intent.status == "pending"
    assert intent.validated_audio_job_id is None
    assert file.audio_jobs.count() == 1
    assert poll().status_code == 204


def test_stale_attempt_replaced_and_late_completion_rejected(settings, caplog):
    """A previous lease cannot publish duration or validate another attempt's output."""
    file = ready_file()
    start_audio_extraction(file.id)
    poll()
    old = file.latest_audio_job
    expired = timezone.now() - timedelta(seconds=1)
    models.AudioJob.objects.filter(pk=old.pk).update(expires_at=expired)
    with capture_audit() as events:
        assert complete(old, duration_seconds=12).status_code == 409
    [completion] = find_events(events, "file.audio_job.complete")
    assert completion["event"]["outcome"] == "failure"
    assert completion["entity"]["target"]["id"] == str(file.pk)
    assert completion["user"]["target"]["id"] == str(file.creator_id)
    assert (
        f"Rejected transcoding completion for audio job {old.id} "
        "(reported_status=success): Attempt has expired."
    ) in caplog.text
    assert poll().status_code == 200
    old.refresh_from_db()
    retry = file.latest_audio_job
    assert old.status == models.AudioJobStatusChoices.STALE
    assert retry.retry_of_id == old.id
    assert retry.output_object.key != old.output_object.key
    assert complete(old, "failure", error="late").status_code == 409
    assert (
        f"Rejected transcoding completion for audio job {old.id} "
        "(reported_status=failure): Attempt is no longer current or was not claimed."
    ) in caplog.text
    models.AudioJob.objects.filter(pk=retry.pk).update(expires_at=expired)
    settings.AUDIO_JOB_MAX_RETRIES = 1
    assert poll().status_code == 204
    assert file.audio_extraction_state == "audio_extraction_failed"


@pytest.mark.parametrize(
    "payload",
    [
        {"status": "success"},
        {"status": "success", "duration_seconds": 0},
        {"status": "success", "duration_seconds": -1},
        {"status": "success", "duration_seconds": "NaN"},
        {"status": "failure"},
        {"status": "failure", "error": "bad", "duration_seconds": 2},
        {"status": "success", "duration_seconds": 2, "error": "bad"},
        {
            "status": "failure",
            "error": "bad",
            "metadata": {"download_seconds": "Infinity"},
        },
    ],
)
def test_invalid_completion_does_not_change_attempt(payload):
    """Malformed results leave the claimed attempt unchanged."""
    file = ready_file()
    job = start_audio_extraction(file.id)
    poll()
    response = worker().post(
        f"/api/internal/{django_settings.API_VERSION}/audio-jobs/transcoding/complete",
        {"id": str(job.id), **payload},
        format="json",
    )
    assert response.status_code == 400
    job.refresh_from_db()
    assert job.status == models.AudioJobStatusChoices.PROCESSING
    assert file.audio_jobs.count() == 1


def test_completion_requires_claim_output_and_correct_mode():
    """Unclaimed work, missing objects, and mode mismatches cannot advance."""
    file = ready_file()
    job = start_audio_extraction(file.id)
    assert complete(job, duration_seconds=2).status_code == 409
    poll()
    assert complete(job, duration_seconds=2).status_code == 409
    response = worker("validation").post(
        f"/api/internal/{django_settings.API_VERSION}/audio-jobs/validation/complete",
        {"id": str(job.id), "status": "success"},
        format="json",
    )
    assert response.status_code == 404
    assert file.audio_jobs.count() == 1


@pytest.mark.parametrize("mode", ["transcoding", "validation"])
@pytest.mark.parametrize("outcome", ["success", "failure"])
@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize(
    "change",
    [
        "soft_delete",
        "hard_delete",
        "retention",
        "auto_hard_delete",
        "lifecycle",
        "upload",
    ],
)
def test_unavailable_files_cannot_claim_or_complete(change, mode, outcome, expired):
    """Deletion and retention prevent further audio processing."""
    file = ready_file()
    start_audio_extraction(file.id)
    if mode == "validation":
        finish_transcoding(file)
    poll(mode)
    job = file.latest_audio_job
    if expired:
        models.AudioJob.objects.filter(pk=job.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
    if change == "soft_delete":
        file.soft_delete()
    elif change == "hard_delete":
        file.soft_delete()
        file.hard_delete()
    elif change == "retention":
        models.File.objects.filter(pk=file.pk).update(
            original_file_data_delete_at=timezone.now()
        )
    elif change == "auto_hard_delete":
        models.File.objects.filter(pk=file.pk).update(
            file_auto_hard_delete_at=timezone.now()
        )
    elif change == "lifecycle":
        models.File.objects.filter(pk=file.pk).update(
            lifecycle_state=models.FileLifecycleStateChoices.ORIGINAL_DATA_DELETED
        )
    else:
        models.File.objects.filter(pk=file.pk).update(
            upload_state=models.FileUploadStateChoices.PENDING
        )
    payload = {"error": "unavailable"} if outcome == "failure" else {}
    if outcome == "success" and mode == "transcoding":
        payload["duration_seconds"] = 12.5
    job_count = file.audio_jobs.count()
    response = complete(job, outcome, **payload)
    assert response.status_code == 410
    assert response.json() == {
        "detail": "File is no longer available for audio processing."
    }
    job.refresh_from_db()
    assert job.status == models.AudioJobStatusChoices.PROCESSING
    assert file.audio_jobs.count() == job_count
    assert poll(mode).status_code == 204


@pytest.mark.django_db(transaction=True)
def test_concurrent_polls_claim_single_attempt():
    """Independent DB connections race through the actual HTTP endpoint."""
    file = ready_file()
    start_audio_extraction(file.id)

    def request_job(_):
        try:
            return poll().status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(request_job, range(2))) == [200, 204]
    assert file.audio_jobs.count() == 1


@pytest.mark.django_db(transaction=True)
def test_concurrent_validation_completions_schedule_one_transcription():
    """Two callback requests serialize and publish one transcription intent."""
    file = ready_file()
    start_audio_extraction(file.pk)
    finish_transcoding(file)
    poll("validation")
    job = file.latest_audio_job

    def report(_):
        try:
            return complete(job).status_code
        finally:
            connections.close_all()

    with patch("core.tasks.file.call_transcribe_service.delay") as transcribe:
        with ThreadPoolExecutor(max_workers=2) as executor:
            assert list(executor.map(report, range(2))) == [200, 200]
        transcribe.assert_called_once()
    assert file.ai_jobs.count() == 1


def test_linked_transcription_uses_its_validated_output_after_new_extraction():
    """An admin restart cannot replace the audio attached to an existing AI intent."""
    file = ready_file(
        audio_extraction_state=models.FileAudioExtractionStateChoices.EXTRACTION_DONE
    )
    validation = file.latest_audio_job
    job = factories.AiFileJobFactory(
        file=file,
        type=models.AiJobTypeChoices.TRANSCRIPT,
        status=models.AiJobStatusChoices.PENDING,
        remote_job_id=None,
        validated_audio_job=validation,
    )
    start_audio_extraction(file.pk)
    models.AudioJob.objects.filter(pk=file.latest_audio_job.pk).update(status="failed")
    response = SimpleNamespace(
        raise_for_status=lambda: None,
        headers={},
        iter_content=lambda **_kwargs: [b'{"job_id": "stable-audio-result"}'],
        close=lambda: None,
    )
    with patch("core.tasks.file.session.post", return_value=response) as post:
        call_transcribe_service(job.pk)
    assert (
        validation.source_job.output_object.key
        in post.call_args.kwargs["json"]["cloud_storage_url"]
    )


def test_admin_restart_preserves_already_validated_transcription_intents(
    django_capture_on_commit_callbacks,
):
    """A new validation creates its own intent rather than rebinding queued older work."""
    file = ready_file(
        audio_extraction_state=models.FileAudioExtractionStateChoices.EXTRACTION_DONE
    )
    previous_validation = file.latest_audio_job
    previous_intent = factories.AiFileJobFactory(
        file=file,
        type=models.AiJobTypeChoices.TRANSCRIPT,
        status=models.AiJobStatusChoices.PENDING,
        remote_job_id=None,
        validated_audio_job=previous_validation,
    )
    start_audio_extraction(file.pk)
    finish_transcoding(file)
    poll("validation")
    with patch("core.tasks.file.call_transcribe_service.delay") as transcribe:
        with django_capture_on_commit_callbacks(execute=True):
            assert complete(file.latest_audio_job).status_code == 200
        transcribe.assert_called_once()
    previous_intent.refresh_from_db()
    assert previous_intent.validated_audio_job_id == previous_validation.id
    assert file.ai_jobs.count() == 2


@pytest.mark.parametrize(
    "state,expected",
    [
        (None, "pending_audio_extraction"),
        (models.FileAudioExtractionStateChoices.EXTRACTING_AUDIO, "extracting_audio"),
        (models.FileAudioExtractionStateChoices.EXTRACTION_DONE, "extraction_done"),
        (
            models.FileAudioExtractionStateChoices.AUDIO_EXTRACTION_FAILED,
            "audio_extraction_failed",
        ),
    ],
)
def test_api_and_queryset_state_resolvers_agree(state, expected):
    """Python and SQL expose the same public extraction states."""
    file = factories.FileFactory(audio_extraction_state=state)
    assert file.audio_extraction_state == expected
    assert (
        models.File.objects.with_audio_state().get(pk=file.pk).audio_extraction_state
        == expected
    )


def test_api_audio_state_stays_extracting_until_validation_succeeds():
    """A new cycle resets done to pending, then stays extracting through validation."""
    file = ready_file(
        audio_extraction_state=models.FileAudioExtractionStateChoices.EXTRACTION_DONE
    )
    client = APIClient()
    client.force_login(file.creator)

    def assert_state(expected):
        assert file.audio_extraction_state == expected
        response = client.get(f"/api/v1.0/files/{file.id}/")
        assert response.status_code == 200
        assert response.data["audio_extraction_state"] == expected

    assert_state("extraction_done")
    transcoding = start_audio_extraction(file.id)
    assert_state("pending_audio_extraction")
    assert poll().status_code == 200
    assert_state("extracting_audio")

    get_storage_for_object(file.original_object).save(
        transcoding.output_object.key, BytesIO(b"audio")
    )
    assert complete(transcoding, duration_seconds=12.5).status_code == 200
    assert file.latest_audio_job.mode == models.AudioJobModeChoices.VALIDATION
    assert file.latest_audio_job.status == models.AudioJobStatusChoices.PENDING
    assert_state("extracting_audio")

    assert poll("validation").status_code == 200
    assert_state("extracting_audio")
    with patch("core.tasks.file.call_transcribe_service.delay"):
        assert complete(file.latest_audio_job).status_code == 200
    assert_state("extraction_done")


@pytest.mark.parametrize(
    "command",
    [
        "purge_deleted_files",
        "clean_pending_files",
        "auto_hard_delete_files",
        "delete_original_files_data",
    ],
)
@pytest.mark.django_db(transaction=True)
def test_cleanup_commands_delete_all_attempt_outputs_and_temporary_key(command):
    """Retried, stale, successful, and legacy outputs are all removed by lifecycle cleanup."""
    file = factories.FileFactory(upload_bytes=b"source")
    storage = get_storage_for_object(file.original_object)
    keys = {
        file.original_object.key,
        file.temporary_upload_object.key,
    }
    legacy = models.ObjectStorageObject.objects.create(
        file=file,
        file_identifier=file.pk,
        kind="audio",
        storage_bucket_name=file.original_object.storage_bucket_name,
        key=f"files/{file.pk}.audio.ogg",
    )
    keys.add(legacy.key)
    for outcome in models.AudioJobStatusChoices.values:
        job = models.AudioJob.objects.create(
            file=file, mode="transcoding", status=outcome
        )
        keys.add(job.output_object.key)
    for key in keys - {file.original_object.key}:
        storage.save(key, BytesIO(b"artifact"))
    old = timezone.now() - timedelta(days=500)
    models.File.objects.filter(pk=file.pk).update(
        created_at=old,
        original_file_data_delete_at=old,
        original_file_data_delete_at_with_grace_period=old,
        file_auto_hard_delete_at=old,
        file_auto_hard_delete_at_with_grace_period=old,
    )
    if command == "purge_deleted_files":
        file.soft_delete()
        file.hard_delete()
    object_ids = {str(pk) for pk in file.storage_objects.values_list("pk", flat=True)}
    with capture_audit() as events:
        call_command(command)
    [run] = find_events(events, "management.command")
    assert run["event"]["outcome"] == "success"
    assert run["lasuite"]["details"]["command"] == command
    run_id = run["lasuite"]["details"]["run_id"]
    deletions = find_events(events, "storage.object.delete")
    assert len(deletions) == len(object_ids)
    assert {
        event["lasuite"]["details"]["object_id"] for event in deletions
    } == object_ids
    for event in deletions:
        assert event["entity"]["target"]["id"] == str(file.pk)
        assert event["lasuite"]["details"]["command"] == command
        assert event["lasuite"]["details"]["run_id"] == run_id
    if command == "clean_pending_files":
        [cleanup] = find_events(events, "file.pending.cleanup")
        assert cleanup["event"]["outcome"] == "success"
        assert cleanup["entity"]["target"]["id"] == str(file.pk)
        assert cleanup["lasuite"]["details"]["run_id"] == run_id
    assert all(not storage.exists(key) for key in keys)
    if command == "delete_original_files_data":
        file.refresh_from_db()
        assert (
            file.lifecycle_state
            == models.FileLifecycleStateChoices.ORIGINAL_DATA_DELETED
        )
    else:
        [purge] = find_events(events, "file.purge")
        assert purge["lasuite"]["details"]["run_id"] == run_id
        assert not models.File.objects.filter(pk=file.pk).exists()


@pytest.mark.parametrize(
    "task", [process_file_deletion, process_original_file_data_deletion]
)
@pytest.mark.django_db(transaction=True)
def test_cleanup_preserves_keys_until_signed_upload_expires(
    task, django_capture_on_commit_callbacks
):
    """Even completed workers may retain a valid PUT URL; cleanup keeps their keys."""
    file = ready_file()
    job = start_audio_extraction(file.id)
    poll()
    if task is process_file_deletion:
        file.soft_delete()
        file.hard_delete()
    audit_context = {"command": "retention-test", "run_id": "test-run"}
    with patch.object(task, "apply_async") as reschedule:
        with django_capture_on_commit_callbacks(execute=True):
            task(file.id, audit_context=audit_context)
        reschedule.assert_called_once()
        assert reschedule.call_args.kwargs["kwargs"] == {"audit_context": audit_context}
    assert models.File.objects.filter(pk=file.pk).exists()
    storage = get_storage_for_object(file.original_object)
    storage.save(job.output_object.key, BytesIO(b"late upload"))
    models.AudioJob.objects.filter(pk=job.pk).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    with capture_audit() as events:
        task(
            *reschedule.call_args.kwargs["args"],
            **reschedule.call_args.kwargs["kwargs"],
        )
    deletions = find_events(events, "storage.object.delete")
    assert deletions
    assert all(
        event["lasuite"]["details"]["run_id"] == audit_context["run_id"]
        for event in deletions
    )
    assert not storage.exists(job.output_object.key)


@pytest.mark.django_db(transaction=True)
def test_migration_preserves_all_states_and_legacy_keys_without_storage_operations():
    """Historical audio migration preserves keys without depending on current models."""
    executor = MigrationExecutor(connection)
    target = executor.loader.graph.leaf_nodes("core")
    old_target = [("core", "0017_aifilejob_docs_creation_in_progress")]
    try:
        executor.migrate(old_target)
        old_apps = executor.loader.project_state(old_target).apps
        old_file = old_apps.get_model("core", "File")
        now = timezone.now()
        files = [
            old_file.objects.create(
                type="audio_recording",
                title="historical",
                filename="recording.ogg",
                duration_seconds=1,
                upload_state="ready",
                storage_bucket_name="dictaphone-media-storage",
                audio_extraction_state=state,
                original_file_data_delete_at=now,
                original_file_data_delete_at_with_grace_period=now,
                file_auto_hard_delete_at=now,
                file_auto_hard_delete_at_with_grace_period=now,
            )
            for state in models.FileAudioExtractionStateChoices.values
        ]
        backfill_target = [("core", "0018_audio_jobs")]
        MigrationExecutor(connection).migrate(backfill_target)
        apps = executor.loader.project_state(backfill_target).apps
        audio_job = apps.get_model("core", "AudioJob")
        migration = import_module("core.migrations.0019_backfill_audio_jobs")
        with (
            patch("core.storage.get_storage_for_object") as storage,
            patch("core.tasks.file.call_transcribe_service.delay") as transcribe,
            patch.object(migration, "BATCH_SIZE", 2),
        ):
            with connection.schema_editor() as schema_editor:
                migration.backfill_audio_jobs(apps, schema_editor)
                job_ids = set(audio_job.objects.values_list("pk", flat=True))
                migration.backfill_audio_jobs(apps, schema_editor)
                assert set(audio_job.objects.values_list("pk", flat=True)) == job_ids
            storage.assert_not_called()
            transcribe.assert_not_called()
        for file in files:
            jobs = audio_job.objects.filter(file_id=file.pk)
            if file.audio_extraction_state == "extraction_done":
                assert jobs.count() == 2
                assert (
                    jobs.get(mode="transcoding").output_key
                    == f"files/{file.pk}.audio.ogg"
                )
            else:
                assert jobs.count() == 1
        # The post-release schema requires tracked references. This historical test
        # removes its fixtures before applying that schema, rather than backfilling data.
        apps.get_model("core", "AiFileJob").objects.all().delete()
        audio_job.objects.all().delete()
        apps.get_model("core", "File").objects.all().delete()
    finally:
        MigrationExecutor(connection).migrate(target)
