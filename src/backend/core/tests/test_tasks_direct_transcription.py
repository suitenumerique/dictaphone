"""Verify routing, result publication, fallback, and safe direct telemetry."""

import json
from time import time
from unittest.mock import Mock, patch

import pytest
import responses
from botocore.exceptions import ClientError
from celery.exceptions import Reject
from kombu.exceptions import OperationalError
from lasuite.future.logging.audit.testing import capture_audit, find_events
from requests import PreparedRequest
from requests_toolbelt import MultipartDecoder

from core import factories
from core.analytics import AnalyticsEvent, UserFeatureFlag
from core.models import (
    AiFileJob,
    AiJobStatusChoices,
    FileAudioExtractionStateChoices,
    TranscriptionPrompt,
    TranscriptionPromptAssignment,
    TranscriptionRoute,
    TranscriptionUsage,
)
from core.storage import get_storage_for_object
from core.tasks import transcription_service
from core.tasks.direct_transcription import transcribe_direct
from core.tasks.file import (
    _after_transcript_stored,
    call_transcribe_service,
    create_transcription_job,
    handle_transcript_received,
)
from core.tasks.retry import DefinitiveHTTPError, RetryableHTTPError

pytestmark = pytest.mark.django_db


@pytest.fixture(name="transcript_job")
def fixture_transcript_job(settings):
    """Reserve a validated transcript job and configure the experimental endpoint."""
    settings.TRANSCRIPTION_SERVICE_BASE_URL = "https://transcription-service.example/v1"
    settings.TRANSCRIPTION_SERVICE_API_KEY = "transcription-service-test-token"
    settings.TRANSCRIPTION_SERVICE_PAYLOAD = {
        "model": "configured-asr-model",
        "response_format": "diarized_json",
    }
    settings.AI_SUMMARY_ENABLED = False
    file = factories.FileFactory(
        upload_bytes=b"audio",
        audio_extraction_state=FileAudioExtractionStateChoices.EXTRACTION_DONE,
    )
    return create_transcription_job(file.pk)


@pytest.mark.parametrize(
    ("env_enabled", "request_fields"),
    [
        (
            True,
            {
                "model": "configured-asr-model",
                "transcription_prompt": "Configured prompt",
            },
        ),
        (
            False,
            {
                "model": "configured-asr-model",
                "transcription_prompt": "Configured prompt",
            },
        ),
        (
            False,
            {
                "transcription_model": "configured-asr-model",
                "transcription_language": "de",
                "diarization_num_speakers": "17",
            },
        ),
    ],
)
@responses.activate
def test_direct_transcription_commits_once(
    settings,
    transcript_job,
    env_enabled: bool,
    request_fields: dict[str, str],
    django_capture_on_commit_callbacks,
) -> None:
    """Both flag sources select the same task and result publication is idempotent."""
    settings.EXPERIMENTAL_DIRECT_TRANSCRIPTION = env_enabled
    settings.TRANSCRIPTION_SERVICE_PAYLOAD = {
        "response_format": "diarized_json",
        **request_fields,
    }
    configured_prompt = request_fields.get("transcription_prompt")
    if env_enabled:
        AiFileJob.objects.filter(pk=transcript_job.pk).update(
            participant_count=3, language="nl"
        )
        prompt = TranscriptionPrompt.objects.create(
            name="Recording vocabulary", text="Use the glossary terms."
        )
        TranscriptionPromptAssignment.objects.create(
            user=transcript_job.file.creator, prompt=prompt
        )
    service_call = responses.post(
        settings.TRANSCRIPTION_SERVICE_BASE_URL + "/audio/transcriptions",
        json={
            "segments": [{"text": "Test", "speaker": "SPEAKER_00"}],
            "schema_version": 99,
            "metadata": {
                "transcription_model": "Untrusted service model",
                "transcription_language": "en",
                "transcription_prompt": "Untrusted service prompt",
                "diarization_num_speakers": 9,
            },
        },
    )

    with (
        patch(
            "core.tasks.file.analytics.is_user_feature_flag_enabled", return_value=True
        ) as flag,
        patch.object(
            transcribe_direct, "apply_async", return_value=Mock(id="direct-task")
        ) as enqueue,
        patch("core.tasks.transcription_service.capture") as capture,
        patch(
            "core.tasks.direct_transcription._after_transcript_stored",
            wraps=_after_transcript_stored,
        ) as follow_up,
        patch("core.analytics.capture_event") as capture_generation,
        capture_audit() as events,
        django_capture_on_commit_callbacks(execute=True),
    ):
        call_transcribe_service(transcript_job.pk)
        call_transcribe_service(transcript_job.pk)
        enqueue.assert_called_once()
        if env_enabled:
            flag.assert_not_called()
        else:
            flag.assert_called_once_with(
                transcript_job.file.creator,
                UserFeatureFlag.EXPERIMENTAL_DIRECT_TRANSCRIPTION,
            )
        for _ in range(2):
            transcribe_direct.apply(
                args=enqueue.call_args.args[0], task_id="direct-task", throw=True
            )

    service_events = find_events(
        events, "experimental.ai_service.transcription_service.transcribe"
    )
    assert [event["event"]["outcome"] for event in service_events] == ["success"], (
        service_events
    )
    assert "asr_model" not in service_events[0]["lasuite"]["details"]
    assert service_events[0]["user"]["target"]["id"] == str(
        transcript_job.file.creator_id
    )
    transcript_job.refresh_from_db()
    assert transcript_job.transcription_route == TranscriptionRoute.DIRECT
    assert transcript_job.transcription_model == "configured-asr-model"
    assert transcript_job.status == AiJobStatusChoices.SUCCESS
    assert transcript_job.remote_job_id is None
    assert (
        TranscriptionUsage.objects.filter(
            ai_job_id=transcript_job.pk, ignored=False
        ).count()
        == 1
    )
    assert service_call.call_count == 1
    prompt_prefix = settings.TRANSCRIPTION_SERVICE_PROMPT_PREFIX
    prompt_suffix = "Use the glossary terms." if env_enabled else configured_prompt
    _assert_transcription_metadata(
        transcript_job,
        service_call.calls[0].request,
        f"{prompt_prefix} {prompt_suffix}" if prompt_suffix else prompt_prefix,
    )
    assert settings.TRANSCRIPTION_SERVICE_PAYLOAD.get("transcription_prompt") == (
        configured_prompt
    )
    assert prompt_prefix not in str(events)
    if prompt_suffix:
        assert prompt_suffix not in str(events)
    follow_up.assert_called_once()
    capture_generation.assert_called_once()
    assert capture_generation.call_args.args == (
        AnalyticsEvent.TRANSCRIPT_GENERATION_SUCCESS,
    )
    assert capture_generation.call_args.kwargs["user"] == transcript_job.file.creator
    properties = capture_generation.call_args.kwargs["properties"]
    assert properties["ai_file_job_id"] == transcript_job.pk
    assert properties["transcript_size"] == len(follow_up.call_args.args[2])
    assert {call.args[1] for call in capture.call_args_list} == {
        AnalyticsEvent.TRANSCRIPT_REQUEST,
        AnalyticsEvent.TRANSCRIPT_SUCCESS,
    }
    capture.assert_any_call(
        transcript_job,
        AnalyticsEvent.TRANSCRIPT_REQUEST,
        "direct-task",
        audio_length=transcript_job.file.duration_seconds,
    )
    assert find_events(events, "experimental.file.ai_job.transcript.direct.enqueue")
    [processed] = find_events(
        events, "experimental.file.ai_job.transcript.direct.process"
    )
    assert processed["event"]["outcome"] == "success"
    assert processed["lasuite"]["details"]["task_id"] == "direct-task"
    assert find_events(events, "file.ai_job.transcript.result.store")


def _assert_transcription_metadata(
    job: AiFileJob, request: PreparedRequest, expected_prompt: str
) -> None:
    """Verify the versioned S3 transcript records the actual multipart fields."""
    parts = MultipartDecoder(request.body, request.headers["Content-Type"])
    sent_fields = {
        part.headers[b"Content-Disposition"].rsplit(b'"', 2)[1]: part.content.decode()
        for part in parts.parts
        if b"; filename=" not in part.headers[b"Content-Disposition"]
    }
    assert sent_fields.get(b"transcription_prompt") == expected_prompt
    sent_model = sent_fields.get(b"model") or sent_fields[b"transcription_model"]
    result_object = job.result_object
    with get_storage_for_object(result_object).open(result_object.key, "rb") as stored:
        result = json.load(stored)
    assert result["schema_version"] == 1
    metadata = result["metadata"]
    assert metadata.keys().isdisjoint(result.keys())
    assert metadata["transcription_model"] == sent_model == job.transcription_model
    assert (
        metadata["transcription_language"]
        == sent_fields.get(b"transcription_language")
        == (job.language or None)
    )
    sent_count = sent_fields.get(b"diarization_num_speakers")
    assert metadata["diarization_num_speakers"] == job.participant_count
    assert sent_count == (
        None if job.participant_count is None else str(job.participant_count)
    )
    assert result["segments"][0]["words"] is None
    assert result["word_segments"] == []
    assert metadata["transcription_prompt"] == expected_prompt


@pytest.mark.parametrize(
    ("http_status", "attempts", "error_class"),
    [
        (400, 1, DefinitiveHTTPError),
        (501, 1, DefinitiveHTTPError),
        (503, 2, RetryableHTTPError),
    ],
)
@responses.activate
def test_direct_transcription_falls_back(
    settings, transcript_job, http_status, attempts, error_class
):
    """Reuse the reserved job and quota after permanent errors or exhausted retries."""
    settings.EXPERIMENTAL_DIRECT_TRANSCRIPTION = True
    secret_body = "sensitive-upstream-response"
    direct = responses.post(
        settings.TRANSCRIPTION_SERVICE_BASE_URL + "/audio/transcriptions",
        status=http_status,
        body=secret_body,
    )
    standard = responses.post(
        settings.AI_SERVICE_URL + "async-jobs/transcribe/",
        json={"job_id": "fallback-job"},
    )

    with (
        patch.object(transcribe_direct, "apply_async") as enqueue,
        patch("core.tasks.transcription_service.capture") as capture,
        patch("core.analytics.capture_event") as capture_generation,
        capture_audit() as events,
    ):
        call_transcribe_service(transcript_job.pk)
        result = transcribe_direct.apply(args=enqueue.call_args.args[0], throw=False)

    assert result.failed()
    assert isinstance(result.result, error_class)
    assert result.result.code == (
        "corrupted_audio_file"
        if http_status == 400
        else "transcription_service_http_error"
    )
    assert result.result.status == http_status
    assert result.result.upstream_url == (
        settings.TRANSCRIPTION_SERVICE_BASE_URL + "/audio/transcriptions"
    )
    transcript_job.refresh_from_db()
    assert transcript_job.transcription_route == TranscriptionRoute.FALLBACK
    assert transcript_job.remote_job_id == "fallback-job"
    assert transcript_job.status == AiJobStatusChoices.PENDING
    assert transcript_job.transcription_model == ""
    assert (
        TranscriptionUsage.objects.filter(
            ai_job_id=transcript_job.pk, ignored=False
        ).count()
        == 1
    )
    assert enqueue.call_count == 1
    assert direct.call_count == attempts
    assert standard.call_count == 1
    assert capture.call_args.args[1] == AnalyticsEvent.TRANSCRIPT_FAILURE
    assert capture.call_args.kwargs["retries"] == attempts - 1
    capture_generation.assert_not_called()
    [processed] = find_events(
        events, "experimental.file.ai_job.transcript.direct.process"
    )
    assert processed["event"]["outcome"] == "failure"
    assert processed["user"]["target"]["id"] == str(transcript_job.file.creator_id)
    assert processed["lasuite"]["details"]["ai_job_id"] == str(transcript_job.pk)
    assert processed["error"]["message"] == result.result.code
    assert find_events(events, "experimental.file.ai_job.transcript.direct.fallback")
    assert find_events(
        events, "experimental.file.ai_job.transcript.direct.fallback.enqueue"
    )
    assert secret_body not in str(result.result)
    assert secret_body not in json.dumps(events)
    assert settings.TRANSCRIPTION_SERVICE_API_KEY not in json.dumps(events)


@pytest.mark.parametrize("submission_fails", [True, False])
@responses.activate
def test_direct_fallback_reports_terminal_generation_failure(
    settings, transcript_job, submission_fails, django_capture_on_commit_callbacks
):
    """A failed fallback emits the legacy failure event once for the job."""
    settings.EXPERIMENTAL_DIRECT_TRANSCRIPTION = True
    settings.EXTERNAL_SOURCE_ALLOWED_URL_PREFIXES = ["https://results.example"]
    transcript_job.transcription_route = TranscriptionRoute.FALLBACK
    transcript_job.save(update_fields=["transcription_route"])
    responses.post(
        settings.AI_SERVICE_URL + "async-jobs/transcribe/",
        json={} if submission_fails else {"job_id": "fallback-job"},
    )
    url = "https://results.example/transcript.json"
    responses.get(url, body="invalid transcript")

    with (
        patch("core.analytics.capture_event") as capture,
        django_capture_on_commit_callbacks(execute=True),
    ):
        if submission_fails:
            with pytest.raises(KeyError, match="job_id"):
                call_transcribe_service(transcript_job.pk)
            call_transcribe_service(transcript_job.pk)
        else:
            call_transcribe_service(transcript_job.pk)
            with pytest.raises(ValueError, match="transcript"):
                handle_transcript_received("fallback-job", url)
            handle_transcript_received("fallback-job", url)

    transcript_job.refresh_from_db()
    assert transcript_job.status == AiJobStatusChoices.FAILED
    capture.assert_called_once()
    assert capture.call_args.args == (AnalyticsEvent.TRANSCRIPT_GENERATION_FAILURE,)
    assert capture.call_args.kwargs["user"] == transcript_job.file.creator
    properties = capture.call_args.kwargs["properties"]
    assert properties["ai_file_job_id"] == transcript_job.pk
    assert properties["file_id"] == transcript_job.file_id
    assert properties["error_code"] == (
        "transcription_submission_failed"
        if submission_fails
        else "transcription_result_processing_failed"
    )


def test_fallback_dispatch_resumes_after_broker_error(transcript_job):
    """A redelivered task retries the handoff without calling the transcription service again."""
    transcript_job.transcription_route = TranscriptionRoute.DIRECT
    transcript_job.save(update_fields=["transcription_route"])
    args = [str(transcript_job.pk), time()]
    with (
        patch.object(
            transcription_service,
            "transcribe",
            side_effect=transcription_service.TranscriptionServiceError(
                "transcription_service_invalid_response"
            ),
        ) as direct,
        patch.object(
            call_transcribe_service, "delay", side_effect=[OperationalError(), None]
        ) as fallback,
    ):
        with pytest.raises(Reject) as rejected:
            transcribe_direct.apply(args=args, throw=False)
        assert rejected.value.requeue
        transcribe_direct.apply(args=args, throw=True)

    direct.assert_called_once()
    assert fallback.call_count == 2
    transcript_job.refresh_from_db()
    assert transcript_job.transcription_route == TranscriptionRoute.FALLBACK


@responses.activate
def test_direct_transcription_recovers_without_dispatching_fallback(
    settings, transcript_job
):
    """A successful retry stays on the direct route and reports its retry count."""
    transcript_job.transcription_route = TranscriptionRoute.DIRECT
    transcript_job.save(update_fields=["transcription_route"])
    url = settings.TRANSCRIPTION_SERVICE_BASE_URL + "/audio/transcriptions"
    unavailable = responses.post(url, status=503)
    successful = responses.post(url, json={"segments": [{"text": "Test"}]})
    with (
        patch.object(call_transcribe_service, "delay") as fallback,
        patch("core.analytics.capture_event") as capture,
    ):
        result = transcribe_direct.apply(
            args=[str(transcript_job.pk), time()], throw=False
        )

    assert result.successful(), result.result
    assert unavailable.call_count == successful.call_count == 1
    transcript_job.refresh_from_db()
    assert transcript_job.transcription_route == TranscriptionRoute.DIRECT
    assert transcript_job.status == AiJobStatusChoices.SUCCESS
    fallback.assert_not_called()
    [success] = [
        call
        for call in capture.call_args_list
        if call.args == (AnalyticsEvent.TRANSCRIPT_SUCCESS,)
    ]
    assert success.kwargs["properties"]["retries"] == 1


def test_direct_transcription_requeues_when_retry_publish_fails():
    """Native retry keeps the original delivery if the broker is unavailable."""
    signature = Mock()
    signature.apply_async.side_effect = OperationalError()
    transcribe_direct.push_request(called_directly=False)
    try:
        with (
            patch.object(
                transcribe_direct, "signature_from_request", return_value=signature
            ),
            pytest.raises(Reject) as rejected,
        ):
            transcribe_direct.retry(
                exc=RetryableHTTPError("transcription_service_http_error", status=503)
            )
        assert rejected.value.requeue
    finally:
        transcribe_direct.pop_request()


@pytest.mark.parametrize(("status", "attempts"), [(409, 2), (502, 1), (None, 2)])
def test_audio_download_uses_configured_retry_statuses(
    settings, transcript_job, status, attempts
):
    """Apply the shared allowlist to S3 responses before falling back."""
    settings.HTTP_RETRYABLE_STATUS_LIST = frozenset({409})
    transcript_job.transcription_route = TranscriptionRoute.DIRECT
    transcript_job.save(update_fields=["transcription_route"])
    storage = Mock()
    client = storage.connection.meta.client
    client.meta.endpoint_url = "https://storage.example"
    client.download_fileobj.side_effect = ClientError(
        {
            "Error": {"Code": "DownloadFailed"},
            "ResponseMetadata": {} if status is None else {"HTTPStatusCode": status},
        },
        "GetObject",
    )
    with (
        patch.object(
            transcription_service, "get_storage_for_object", return_value=storage
        ),
        patch.object(
            transcription_service, "get_storage_bucket_name", return_value="results"
        ),
        patch.object(call_transcribe_service, "delay") as fallback,
    ):
        result = transcribe_direct.apply(
            args=[str(transcript_job.pk), time()], throw=False
        )

    error_class = RetryableHTTPError if attempts > 1 else DefinitiveHTTPError
    assert isinstance(result.result, error_class)
    assert result.result.status == status
    assert client.download_fileobj.call_count == attempts
    fallback.assert_called_once_with(transcript_job.pk)
