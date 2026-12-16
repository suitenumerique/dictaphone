"""Dedicated Celery workflow for experimental direct transcription."""

import logging
from time import perf_counter_ns, time

from django.conf import settings
from django.db import transaction
from django.utils import timezone

import sentry_sdk
from celery.exceptions import Reject
from celery.utils.time import get_exponential_backoff_interval
from kombu.exceptions import KombuError
from lasuite.future.logging import audit

from core import analytics
from core.auditing import audit_direct_transcription
from core.models import (
    AiFileJob,
    AiJobStatusChoices,
    AiJobTypeChoices,
    FileLifecycleStateChoices,
    TranscriptionRoute,
)
from core.payloads import result_limit
from core.tasks import transcription_service
from core.tasks.constants import DIRECT_TRANSCRIPTION_TASK, TRANSCRIPTION_QUEUE
from core.tasks.file import (
    _after_transcript_stored,
    _complete_ai_job,
    call_transcribe_service,
)

from dictaphone.celery_app import app

logger = logging.getLogger(__name__)


@transaction.atomic
def _get_direct_transcript_job(job_id):
    """Wait for dispatch to commit before reading the reserved audio and route."""
    return (
        AiFileJob.objects.select_for_update(of=("self",))
        .select_related(
            "file__creator", "validated_audio_job__source_job__output_object"
        )
        .filter(
            pk=job_id,
            type=AiJobTypeChoices.TRANSCRIPT,
            status=AiJobStatusChoices.PENDING,
            remote_job_id__isnull=True,
        )
        .first()
    )


@transaction.atomic
def _switch_to_fallback(job):
    """Win the terminal transition only if no delivery completed the direct route."""
    # QuerySet.update checks the route and status under the same row lock as publication.
    return AiFileJob.objects.filter(
        pk=job.pk,
        status=AiJobStatusChoices.PENDING,
        transcription_route=TranscriptionRoute.DIRECT,
    ).update(transcription_route=TranscriptionRoute.FALLBACK, updated_at=timezone.now())


def _dispatch_fallback(job, task_id):
    """Redelivery resumes fallback dispatch if the broker could not accept it."""
    try:
        call_transcribe_service.delay(job.pk)
    except KombuError:
        audit_direct_transcription(
            job,
            "fallback.enqueue",
            outcome=audit.Outcome.FAILURE,
            task_id=task_id,
            error="broker_error",
        )
        raise Reject("Transcription fallback enqueue failed", requeue=True) from None
    audit_direct_transcription(job, "fallback.enqueue", task_id=task_id)


def _retry_direct_transcription(task, error, started_at):
    countdown = get_exponential_backoff_interval(
        factor=settings.CELERY_TASK_RETRY_BACKOFF_SECONDS,
        retries=task.request.retries,
        maximum=settings.CELERY_TASK_RETRY_BACKOFF_MAX_SECONDS,
        full_jitter=settings.CELERY_TASK_RETRY_JITTER,
    )
    try:
        raise task.retry(
            exc=error, countdown=countdown, kwargs={"started_at": started_at}
        )
    except Reject:
        # Celery normally discards the original delivery if retry publication fails.
        raise Reject("Transcription retry enqueue failed", requeue=True) from None


def _run_direct_transcription(job):
    """Call the transcription service and commit the resulting bytes before any follow-ups."""
    if job.file.lifecycle_state != FileLifecycleStateChoices.ACTIVE:
        raise transcription_service.TranscriptionServiceError("file_not_active")
    if job.validated_audio_job is None or job.validated_audio_job.source_job is None:
        raise transcription_service.TranscriptionServiceError("audio_unavailable")
    transcript, request_id, duration = transcription_service.transcribe(job)
    content = transcript.model_dump_json(exclude_unset=True).encode("utf-8")
    if len(content) > result_limit("transcript"):
        raise transcription_service.TranscriptionServiceError(
            "transcription_service_response_too_large"
        )
    completed = _complete_ai_job(
        job.pk,
        content,
        request_id=request_id,
        started_at_ns=perf_counter_ns(),
        transcription_model=settings.TRANSCRIPTION_SERVICE_ASR_MODEL,
    )
    return completed, transcript, content, duration


@app.task(
    bind=True,
    name=DIRECT_TRANSCRIPTION_TASK,
    queue=TRANSCRIPTION_QUEUE,
    acks_late=True,
    reject_on_worker_lost=True,
    ignore_result=True,
    max_retries=settings.CELERY_TASK_RETRY_MAX_RETRIES,
)
def transcribe_direct(self, job_id, queued_at, *, started_at=None):
    """Transcribe a reserved job or send it to the standard route after final failure."""
    started_at = time() if started_at is None else started_at
    job = _get_direct_transcript_job(job_id)
    if job is None:
        return
    if job.transcription_route == TranscriptionRoute.FALLBACK:
        _dispatch_fallback(job, self.request.id)
        return
    if job.transcription_route != TranscriptionRoute.DIRECT:
        return

    error = None
    try:
        completed, transcript, content, duration = _run_direct_transcription(job)
    except transcription_service.TranscriptionServiceError as exc:
        error = exc
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        # Do not let storage SDK errors, validation inputs or request data reach Celery.
        logger.warning(
            "Direct transcription %s failed (%s)", job.pk, type(exc).__name__
        )
        error = transcription_service.TranscriptionServiceError(
            "direct_transcription_failed", retryable=True
        )

    properties = {
        "queuing_time": round(started_at - queued_at, 2),
        "execution_time": round(time() - started_at, 2),
        "retries": self.request.retries,
        "audio_length": job.file.duration_seconds,
        "asr_model": settings.TRANSCRIPTION_SERVICE_ASR_MODEL,
    }
    if error is not None:
        if (
            error.retryable
            and self.request.retries < settings.CELERY_TASK_RETRY_MAX_RETRIES
        ):
            _retry_direct_transcription(self, error, started_at)
        if _switch_to_fallback(job):
            audit_direct_transcription(
                job, "fallback", task_id=self.request.id, error=error.code
            )
            transcription_service.capture(
                job,
                analytics.AnalyticsEvent.TRANSCRIPT_FAILURE,
                self.request.id,
                error_code=error.code,
                exception_type=type(error).__name__,
                **properties,
            )
            # Report a fresh exception with safe fields and no transport exception chain.
            with sentry_sdk.new_scope() as scope:
                scope.set_tag("transcription_error", error.code)
                scope.set_extra("ai_job_id", str(job.pk))
                scope.set_extra("http_status", error.status)
                sentry_sdk.capture_exception(
                    transcription_service.TranscriptionServiceError(error.code)
                )
            _dispatch_fallback(job, self.request.id)
    elif completed:
        transcription_service.capture(
            job,
            analytics.AnalyticsEvent.TRANSCRIPT_SUCCESS,
            self.request.id,
            transcription_time=duration,
            **properties,
            **transcription_service.transcript_properties(transcript),
        )
        _after_transcript_stored(job, transcript, content)
