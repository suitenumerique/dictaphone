"""Dedicated Celery workflow for experimental direct transcription."""

import logging
from functools import partial
from time import perf_counter_ns, time
from typing import Any, override

from django.db import transaction
from django.utils import timezone

from celery import Task, signals
from celery.exceptions import Reject, Retry
from kombu.exceptions import KombuError
from lasuite.future.logging import audit

from core import analytics
from core.auditing import audit_direct_transcription
from core.models import (
    AiFileJob,
    AiJobStatusChoices,
    AiJobTypeChoices,
    FileLifecycleStateChoices,
    TranscriptionPrompt,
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
from core.tasks.retry import (
    RedactedHTTPError,
    RetryableHTTPError,
    build_retry_task_options,
)
from core.webhook_models import WhisperXResponse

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


class DirectTranscriptionTask(Task):  # pylint: disable=abstract-method
    """Keep the original delivery if Celery cannot publish a retry or fallback."""

    @override
    def retry(self, *args: Any, **kwargs: Any) -> Retry:
        """Forward Celery's retry options and requeue on broker publish failure."""
        try:
            return super().retry(*args, **kwargs)
        except Reject:
            # Celery's default rejection discards the delivery on publish failure.
            raise Reject("Transcription retry enqueue failed", requeue=True) from None

    @override
    def after_return(self, *args: Any, **kwargs: Any) -> None:
        """Requeue the delivery if the failure handler could not enqueue fallback."""
        # Celery catches exceptions from signal receivers. Reject from the task hook
        # so the worker requeues the original delivery and resumes the handoff.
        if getattr(self.request, "fallback_dispatch_failed", False):
            raise Reject("Transcription fallback enqueue failed", requeue=True)
        super().after_return(*args, **kwargs)


def _run_direct_transcription(
    job: AiFileJob,
) -> tuple[bool, WhisperXResponse, bytes, float]:
    """Call the transcription service and commit the resulting bytes before any follow-ups."""
    if job.file.lifecycle_state != FileLifecycleStateChoices.ACTIVE:
        raise transcription_service.TranscriptionServiceError("file_not_active")
    if job.validated_audio_job is None or job.validated_audio_job.source_job is None:
        raise transcription_service.TranscriptionServiceError("audio_unavailable")
    transcript, request_id, duration = transcription_service.transcribe(
        job, transcription_prompt=TranscriptionPrompt.resolve(job.file.creator)
    )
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
        transcription_model=transcription_service.get_asr_model(),
    )
    return completed, transcript, content, duration


def _attempt_properties(
    job: AiFileJob, queued_at: float, started_at: float, retries: int
) -> dict[str, str | int | float]:
    """Build analytics properties from wall-clock times carried across retries."""
    return {
        "queuing_time": round(started_at - queued_at, 2),
        "execution_time": round(time() - started_at, 2),
        "retries": retries,
        "audio_length": job.file.duration_seconds,
        "asr_model": transcription_service.get_asr_model(),
    }


@app.task(
    base=DirectTranscriptionTask,
    bind=True,
    name=DIRECT_TRANSCRIPTION_TASK,
    queue=TRANSCRIPTION_QUEUE,
    acks_late=True,
    reject_on_worker_lost=True,
    ignore_result=True,
    **build_retry_task_options(
        autoretry_for=(
            RetryableHTTPError,
            transcription_service.RetryableTranscriptionError,
        )
    ),
)
def transcribe_direct(
    self: DirectTranscriptionTask,
    job_id: str,
    queued_at: float,
    *,
    started_at: float | None = None,
) -> None:
    """Transcribe a reserved job, or resume a fallback handoff on redelivery."""
    started_at = time() if started_at is None else started_at
    # Native autoretry builds the next delivery from the request's arguments.
    self.request.kwargs = {**self.request.kwargs, "started_at": started_at}
    job = _get_direct_transcript_job(job_id)
    if job is None:
        return
    if job.transcription_route == TranscriptionRoute.FALLBACK:
        _dispatch_fallback(job, self.request.id)
        return
    if job.transcription_route != TranscriptionRoute.DIRECT:
        return

    try:
        completed, transcript, content, duration = _run_direct_transcription(job)
    except RedactedHTTPError, transcription_service.TranscriptionServiceError:
        raise
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        # Do not let storage SDK errors, validation inputs or request data reach Celery.
        logger.warning(
            "Direct transcription %s failed (%s)", job.pk, type(exc).__name__
        )
        raise transcription_service.RetryableTranscriptionError(
            "direct_transcription_failed"
        ) from None

    if completed:
        transaction.on_commit(
            partial(
                audit_direct_transcription, job, "process", task_id=self.request.id
            ),
            robust=True,
        )
        transcription_service.capture(
            job,
            analytics.AnalyticsEvent.TRANSCRIPT_SUCCESS,
            self.request.id,
            transcription_time=duration,
            **_attempt_properties(job, queued_at, started_at, self.request.retries),
            **transcription_service.transcript_properties(transcript),
        )
        _after_transcript_stored(job, transcript, content)


@signals.task_failure.connect(sender=transcribe_direct)
def handle_direct_transcription_failure(
    sender: DirectTranscriptionTask,
    task_id: str,
    exception: BaseException,
    args: tuple[Any, ...] | list[Any],
    kwargs: dict[str, Any],
    **_: object,
) -> None:
    """Commit and dispatch fallback after a definitive failure or retry exhaustion."""
    job_id = args[0] if args else kwargs["job_id"]
    job = _get_direct_transcript_job(job_id)
    if job is None or not _switch_to_fallback(job):
        return

    error_code = (
        exception.code
        if isinstance(
            exception,
            (RedactedHTTPError, transcription_service.TranscriptionServiceError),
        )
        else "direct_transcription_failed"
    )
    audit_direct_transcription(
        job, "process", outcome=audit.Outcome.FAILURE, task_id=task_id, error=error_code
    )
    audit_direct_transcription(job, "fallback", task_id=task_id, error=error_code)
    queued_at = args[1] if len(args) > 1 else kwargs["queued_at"]
    started_at = kwargs.get("started_at", time())
    # Fallback still owns the pending job. Report only the direct attempt here.
    transcription_service.capture(
        job,
        analytics.AnalyticsEvent.TRANSCRIPT_FAILURE,
        task_id,
        error_code=error_code,
        exception_type=type(exception).__name__,
        **_attempt_properties(job, queued_at, started_at, sender.request.retries),
    )
    try:
        _dispatch_fallback(job, task_id)
    except Reject:
        sender.request.fallback_dispatch_failed = True
