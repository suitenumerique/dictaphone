"""Transcription service transport and analytics shared by direct transcript attempts."""

import json
import logging
from collections import Counter
from tempfile import TemporaryFile
from time import perf_counter_ns
from typing import IO, Literal

from django.conf import settings

import requests
from botocore.exceptions import BotoCoreError, ClientError
from lasuite.future.logging import audit
from pydantic import BaseModel
from requests_toolbelt import MultipartEncoder

from core import analytics
from core.auditing import log_service_call, outbound_request_id
from core.models import AiFileJob, ObjectStorageObject
from core.payloads import PayloadLimitExceeded, read_response, result_limit
from core.storage import get_storage_bucket_name, get_storage_for_object
from core.tasks.retry import (
    DefinitiveHTTPError,
    RedactedHTTPError,
    RetryableHTTPError,
    is_retryable_http_status,
    safe_request_error,
)
from core.webhook_models import WhisperXResponse

logger = logging.getLogger(__name__)


class TranscriptionServiceError(Exception):
    """A definitive local or validation failure with a safe diagnostic code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class RetryableTranscriptionError(TranscriptionServiceError):
    """A transient transcription failure outside the HTTP request."""


class TranscriptionMetadata(BaseModel):
    """Model, language, speaker count, and optional prompt from the direct request."""

    transcription_model: str
    # Null records that the request left language or speaker detection automatic.
    transcription_language: str | None
    diarization_num_speakers: int | None
    transcription_prompt: str | None = None


class DirectTranscriptResult(WhisperXResponse):
    """Versioned transcript with metadata from the successful direct request."""

    schema_version: Literal[1]
    metadata: TranscriptionMetadata


def _download_audio(obj: ObjectStorageObject, audio: IO[bytes]) -> None:
    """Stage audio on disk so the multipart upload can stream with a known length."""
    endpoint_url = None
    try:
        storage = get_storage_for_object(obj)
        client = storage.connection.meta.client
        endpoint_url = client.meta.endpoint_url
        client.download_fileobj(get_storage_bucket_name(storage), obj.key, audio)
        audio.seek(0)
    except ClientError as exc:
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        error_class = (
            RetryableHTTPError
            if status is None or is_retryable_http_status(status)
            else DefinitiveHTTPError
        )
        raise error_class(
            "audio_download_failed", endpoint_url, type(exc).__name__, status
        ) from None
    except BotoCoreError, OSError:
        raise RetryableTranscriptionError("audio_download_failed") from None


def _parse_response(
    content: bytes,
    *,
    request_payload: dict[str, str],
    transcription_language: str | None,
    diarization_num_speakers: int | None,
) -> DirectTranscriptResult:
    """Validate the transcript and attach metadata from the outgoing request."""
    try:
        payload = json.loads(content)
        # Endpoints can omit either representation when alignment is unavailable.
        payload.setdefault("word_segments", [])
        for segment in payload["segments"]:
            segment.setdefault("words", None)
        # The app owns the schema version and records the request, even if echoed.
        payload["schema_version"] = 1
        metadata = {
            "transcription_model": get_asr_model(request_payload),
            "transcription_language": transcription_language,
            "diarization_num_speakers": diarization_num_speakers,
        }
        if (
            transcription_prompt := request_payload.get("transcription_prompt")
        ) is not None:
            metadata["transcription_prompt"] = transcription_prompt
        payload["metadata"] = metadata
        return DirectTranscriptResult.model_validate(payload)
    except AttributeError, KeyError, TypeError, ValueError:
        raise TranscriptionServiceError(
            "transcription_service_invalid_response"
        ) from None


def _post_transcription(
    job: AiFileJob,
    url: str,
    audio: IO[bytes],
    request_id: str,
    payload: dict[str, str],
) -> DirectTranscriptResult:
    """Send configured multipart fields with job hints and parse a bounded response."""
    # The job owns its recording hints, including whether to omit them.
    transcription_language = job.language or None
    diarization_num_speakers = job.participant_count
    fields = {
        **payload,
        "transcription_language": transcription_language,
        "transcription_word_timestamps": "true",
        "diarization_num_speakers": (
            str(diarization_num_speakers)
            if diarization_num_speakers is not None
            else None
        ),
        "audio_duration_seconds": str(job.file.duration_seconds),
        "file": ("audio.ogg", audio, "audio/ogg"),
    }
    body = MultipartEncoder(
        [(key, value) for key, value in fields.items() if value is not None]
    )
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
            if status == 400:
                raise DefinitiveHTTPError("corrupted_audio_file", url, status=status)
            if not 200 <= status < 300:
                error_class = (
                    RetryableHTTPError
                    if is_retryable_http_status(status)
                    else DefinitiveHTTPError
                )
                raise error_class(
                    "transcription_service_http_error", url, status=status
                )
            return _parse_response(
                read_response(response, result_limit("transcript")),
                request_payload=payload,
                transcription_language=transcription_language,
                diarization_num_speakers=diarization_num_speakers,
            )
    except PayloadLimitExceeded:
        raise TranscriptionServiceError(
            "transcription_service_response_too_large"
        ) from None
    except requests.RequestException as exc:
        raise safe_request_error(
            exc, "transcription_service_transport_error", url
        ) from None
    except OSError:
        raise RetryableTranscriptionError(
            "transcription_service_transport_error"
        ) from None


def get_asr_model(payload: dict[str, str] | None = None) -> str:
    """Return the request's model, defaulting to the configured request payload."""
    if payload is None:
        payload = settings.TRANSCRIPTION_SERVICE_PAYLOAD
    return payload.get("model", "") or payload.get("transcription_model", "")


def transcribe(
    job: AiFileJob, *, transcription_prompt: str | None = None
) -> tuple[DirectTranscriptResult, str, float]:
    """Return the transcript, request ID, and service call duration in seconds.

    The job must reference validated audio. The service prefix precedes the resolved
    prompt, which takes precedence over the configured payload prompt. The transcript
    records the model, language, full prompt, and speaker count.
    Raises sanitized errors suitable for task results and audit events.
    """
    payload = settings.TRANSCRIPTION_SERVICE_PAYLOAD
    if not settings.TRANSCRIPTION_SERVICE_BASE_URL or not get_asr_model(payload):
        raise TranscriptionServiceError("transcription_service_not_configured")
    url = settings.TRANSCRIPTION_SERVICE_BASE_URL.rstrip("/") + "/audio/transcriptions"
    request_id = outbound_request_id()
    if transcription_prompt is None:
        transcription_prompt = payload.get("transcription_prompt")
    prompt = " ".join(
        part
        for part in (settings.TRANSCRIPTION_SERVICE_PROMPT_PREFIX, transcription_prompt)
        if part
    )
    payload = {**payload, "transcription_prompt": prompt}
    with TemporaryFile() as audio:
        _download_audio(job.validated_audio_job.source_job.output_object, audio)
        started = perf_counter_ns()
        error = None
        try:
            transcript = _post_transcription(job, url, audio, request_id, payload)
        except (RedactedHTTPError, TranscriptionServiceError) as exc:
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
                duration=duration,
                error=error.code if error else None,
                http_status=getattr(error, "status", None),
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
