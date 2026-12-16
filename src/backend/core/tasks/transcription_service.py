"""Transcription service transport and analytics shared by direct transcript attempts."""

import json
import logging
from collections import Counter
from tempfile import TemporaryFile
from time import perf_counter_ns
from typing import IO

from django.conf import settings

import requests
from botocore.exceptions import BotoCoreError, ClientError
from lasuite.future.logging import audit
from requests_toolbelt import MultipartEncoder

from core import analytics
from core.auditing import log_service_call, outbound_request_id
from core.models import AiFileJob, ObjectStorageObject
from core.payloads import PayloadLimitExceeded, read_response, result_limit
from core.storage import get_storage_bucket_name, get_storage_for_object
from core.webhook_models import WhisperXResponse

logger = logging.getLogger(__name__)


class TranscriptionServiceError(Exception):
    """An error safe for logs and Sentry, with no upstream input or response."""

    def __init__(
        self, code: str, *, retryable: bool = False, status: int | None = None
    ) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable
        self.status = status


def _download_audio(obj: ObjectStorageObject, audio: IO[bytes]) -> None:
    """Stage audio on disk so the multipart upload can stream with a known length."""
    try:
        storage = get_storage_for_object(obj)
        storage.connection.meta.client.download_fileobj(
            get_storage_bucket_name(storage), obj.key, audio
        )
        audio.seek(0)
    except ClientError as exc:
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        raise TranscriptionServiceError(
            "audio_download_failed", retryable=status not in {403, 404}, status=status
        ) from None
    except BotoCoreError, OSError:
        raise TranscriptionServiceError(
            "audio_download_failed", retryable=True
        ) from None


def _parse_response(content: bytes) -> WhisperXResponse:
    """Validate the transcript without including response values in errors."""
    try:
        payload = json.loads(content)
        # Endpoints can omit either representation when alignment is unavailable.
        payload.setdefault("word_segments", [])
        for segment in payload["segments"]:
            segment.setdefault("words", None)
        return WhisperXResponse.model_validate(payload)
    except AttributeError, KeyError, TypeError, ValueError:
        raise TranscriptionServiceError(
            "transcription_service_invalid_response"
        ) from None


def _post_transcription(
    job: AiFileJob, url: str, audio: IO[bytes], request_id: str
) -> WhisperXResponse:
    """Send Meet's multipart request and bound the response before parsing it."""
    fields: list[tuple[str, str | tuple[str, IO[bytes], str]]] = [
        ("model", settings.TRANSCRIPTION_SERVICE_ASR_MODEL),
        ("timestamp_granularities", "word"),
        ("timestamp_granularities", "segment"),
        ("response_format", settings.TRANSCRIPTION_SERVICE_RESPONSE_FORMAT),
        ("file", ("audio.ogg", audio, "audio/ogg")),
    ]
    if job.language:
        fields.append(("language", job.language))
    body = MultipartEncoder(fields)
    headers = {
        "Content-Type": body.content_type,
        "User-Agent": settings.APP_EXTERNAL_USER_AGENT,
        "X-Request-ID": request_id,
    }
    if settings.TRANSCRIPTION_SERVICE_API_KEY:
        headers["Authorization"] = f"Bearer {settings.TRANSCRIPTION_SERVICE_API_KEY}"

    try:
        with requests.post(
            url,
            data=body,
            headers=headers,
            timeout=(
                settings.TRANSCRIPTION_SERVICE_CONNECT_TIMEOUT,
                settings.TRANSCRIPTION_SERVICE_READ_TIMEOUT,
            ),
            allow_redirects=False,
            stream=True,
        ) as response:
            status = response.status_code
            if not 200 <= status < 300:
                raise TranscriptionServiceError(
                    "corrupted_audio_file"
                    if status == 400
                    else "transcription_service_http_error",
                    retryable=status in {408, 429} or status >= 500,
                    status=status,
                )
            return _parse_response(read_response(response, result_limit("transcript")))
    except PayloadLimitExceeded:
        raise TranscriptionServiceError(
            "transcription_service_response_too_large"
        ) from None
    except requests.RequestException, OSError:
        raise TranscriptionServiceError(
            "transcription_service_transport_error", retryable=True
        ) from None


def transcribe(job: AiFileJob) -> tuple[WhisperXResponse, str, float]:
    """Return the transcript, request ID, and service call duration in seconds.

    The job must reference validated audio. Raises TranscriptionServiceError
    for service configuration, download, or transcription failures.
    """
    if (
        not settings.TRANSCRIPTION_SERVICE_BASE_URL
        or not settings.TRANSCRIPTION_SERVICE_ASR_MODEL
    ):
        raise TranscriptionServiceError("transcription_service_not_configured")
    url = settings.TRANSCRIPTION_SERVICE_BASE_URL.rstrip("/") + "/audio/transcriptions"
    request_id = outbound_request_id()
    with TemporaryFile() as audio:
        _download_audio(job.validated_audio_job.source_job.output_object, audio)
        started = perf_counter_ns()
        error = None
        try:
            transcript = _post_transcription(job, url, audio, request_id)
        except TranscriptionServiceError as exc:
            error = exc
            raise
        finally:
            duration = perf_counter_ns() - started
            log_service_call(
                "experimental.ai_service.transcription_service.transcribe",
                job.file,
                url,
                "transcription-service",
                request_id=request_id,
                outcome=audit.Outcome.FAILURE if error else audit.Outcome.SUCCESS,
                ai_job_id=str(job.pk),
                asr_model=settings.TRANSCRIPTION_SERVICE_ASR_MODEL,
                duration=duration,
                error=error.code if error else None,
                http_status=error.status if error else None,
            )
    return transcript, request_id, round(duration / 1e9, 2)


def capture(
    job: AiFileJob,
    event: analytics.AnalyticsEvent,
    task_id: str | None,
    **properties: str | int | float | None,
) -> None:
    """Publish Meet events under Dictaphone's existing PostHog identity."""
    try:
        analytics.capture_event(
            event,
            user=job.file.creator,
            properties={
                "task_id": task_id,
                "ai_file_job_id": str(job.pk),
                "file_id": str(job.file_id),
                "language": job.language,
                **properties,
            },
        )
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        # An analytics backend must not change the result of the job.
        logger.warning("Failed to capture %s for transcript %s", event, job.pk)


def transcript_properties(transcript: WhisperXResponse) -> dict[str, str | int]:
    """Match Meet's aggregate properties without sending transcript content."""
    segments = transcript.segments
    if not segments:
        return {"transcription_empty": "true", "number_speakers": 0}
    counts = Counter(segment.speaker or "UNKNOWN_SPEAKER" for segment in segments)
    return {
        "transcription_empty": "false",
        "speakers_count": len(counts),
        "segments_count": len(segments),
        "speakers_distribution": json.dumps(
            {
                f"SPEAKER_{index:02}": round(count / len(segments) * 100, 2)
                for index, count in enumerate(counts.values())
            }
        ),
        "text_length": sum(len(segment.text) for segment in segments),
    }
