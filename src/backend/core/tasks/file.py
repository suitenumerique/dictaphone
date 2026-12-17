"""
Tasks related to files.
"""

import json
import logging
from datetime import timedelta
from math import ceil
from time import perf_counter_ns, time
from urllib.parse import urljoin
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.db.models import Max, Sum
from django.utils import timezone

import requests as requests_lib
from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    IncompleteReadError,
    ReadTimeoutError,
    ResponseStreamingError,
)
from celery import Task
from kombu.exceptions import KombuError
from lasuite.future.logging import audit
from pydantic import ValidationError

from core import analytics
from core.auditing import (
    audit_direct_transcription,
    file_target,
    log_service_call,
    outbound_request_id,
)
from core.configuration import get_profile_for_email
from core.external_sources import fetch_external_source
from core.models import (
    AiFileJob,
    AiJobFailureReasonChoices,
    AiJobStatusChoices,
    AiJobTypeChoices,
    AudioJobModeChoices,
    AudioJobStatusChoices,
    File,
    FileLifecycleStateChoices,
    TranscriptionRoute,
    TranscriptionUsage,
)
from core.object_storage import (
    delete_file_objects,
    store_result,
)
from core.payloads import (
    PayloadLimitExceeded,
    read_response,
    read_stored_result,
    result_limit,
)
from core.storage import get_storage_for_object
from core.tasks import transcription_service
from core.tasks.constants import (
    BACKEND_QUEUE,
    DIRECT_TRANSCRIPTION_TASK,
    TRANSCRIPTION_QUEUE,
)
from core.tasks.mail import send_transcription_ready_email
from core.tasks.retry import (
    RedactedHTTPError,
    RetryableHTTPError,
    build_retry_task_options,
    is_retryable_http_status,
    safe_request_error,
)
from core.utils import (
    acquire_transaction_lock,
    format_transcript,
    generate_download_object_url,
    redact_url,
)
from core.webhook_models import WhisperXResponse

from dictaphone.celery_app import app

logger = logging.getLogger(__name__)
_USE_FILE_PARTICIPANT_COUNT = object()


class DocumentCreationAlreadyInProgress(Exception):
    """Raised when another worker already owns the Docs creation claim."""


class TranscriptionAlreadyPending(ValueError):
    """Raised when a user retries a file with a pending transcript job."""


def _parse_transcript(content):
    """Validate transcript data without exposing invalid values in exceptions."""
    try:
        return WhisperXResponse.model_validate_json(content)
    except ValidationError:
        raise ValueError("Invalid transcript data") from None


session = requests_lib.Session()
session.headers.update({"User-Agent": settings.APP_EXTERNAL_USER_AGENT})


@app.task(queue=BACKEND_QUEUE)
@transaction.atomic
def process_file_deletion(file_id, *, audit_context=None):
    """
    Process the deletion of a file.
    Delete its storage objects before removing the database record.
    Preserve the originating command's audit context if cleanup is deferred.
    """
    logger.info("Processing file deletion for %s", file_id)
    try:
        file = File.objects.select_for_update(no_key=True).get(id=file_id)
    except File.DoesNotExist:
        logger.error("Item %s does not exist", file_id)
        return

    if file.hard_deleted_at is None:
        logger.error("To process a file deletion, it must be hard deleted first.")
        return

    if _defer_audio_cleanup(file, process_file_deletion, audit_context=audit_context):
        return

    delete_file_objects(file, audit_context=audit_context)


@app.task(queue=BACKEND_QUEUE)
@transaction.atomic
def process_original_file_data_deletion(file_id, *, audit_context=None):
    """Delete only original file data, preserving command attribution on retries."""
    logger.info("Processing original file data deletion for %s", file_id)
    try:
        file = File.objects.select_for_update(no_key=True).get(id=file_id)
    except File.DoesNotExist:
        logger.error("Item %s does not exist", file_id)
        return

    if file.hard_deleted_at is not None:
        return
    file.lifecycle_state = FileLifecycleStateChoices.PENDING_ORIGINAL_DATA_DELETION
    file.save(update_fields=["lifecycle_state"])
    if _defer_audio_cleanup(
        file, process_original_file_data_deletion, audit_context=audit_context
    ):
        return
    delete_file_objects(file, original_only=True, audit_context=audit_context)
    file.lifecycle_state = FileLifecycleStateChoices.ORIGINAL_DATA_DELETED
    file.save(update_fields=["lifecycle_state"])


def _defer_audio_cleanup(file, task, *, audit_context):
    """Keep keys and tombstones until outstanding signed uploads expire."""
    deadline = file.audio_jobs.aggregate(deadline=Max("expires_at"))["deadline"]
    if deadline and deadline > timezone.now():
        countdown = ceil((deadline - timezone.now()).total_seconds()) + 1
        # A deferred task can execute in a different worker after the command exits.
        kwargs = {"audit_context": audit_context} if audit_context is not None else None
        transaction.on_commit(
            lambda: task.apply_async(args=[file.id], kwargs=kwargs, countdown=countdown)
        )
        return True
    return False


def _duration_is_allowed(file):
    """Return whether the validated or declared duration meets upload restrictions."""
    if not settings.FILE_UPLOAD_APPLY_RESTRICTIONS:
        return True

    max_duration_seconds = settings.FILE_UPLOAD_MEDIA_MAX_DURATION_SECONDS
    return (
        file.duration_seconds is not None
        and file.duration_seconds <= max_duration_seconds
    )


def _validate_transcription_audio(file, validation):
    """Require an active file and an existing, successfully validated audio output."""
    if file.lifecycle_state != FileLifecycleStateChoices.ACTIVE:
        raise ValueError("Cannot transcribe when file is not in active state")
    extraction_done = (
        validation is not None
        and validation.file_id == file.pk
        and validation.mode == AudioJobModeChoices.VALIDATION
        and validation.status == AudioJobStatusChoices.SUCCESS
        and validation.source_job is not None
        and get_storage_for_object(validation.source_job.output_object).exists(
            validation.source_job.output_object.key
        )
    )
    if not extraction_done:
        raise ValueError("Cannot transcribe without successfully validated audio")


@transaction.atomic
def create_transcription_job(
    file_id,
    language=None,
    *,
    allow_pending=True,
    participant_count=_USE_FILE_PARTICIPANT_COUNT,
):
    """Reserve a transcript job with validated audio and a snapshot of its options.

    An omitted count uses the locked file's hint. An explicit None selects
    automatic detection for this job.
    """
    file = File.objects.select_for_update().get(pk=file_id)
    if (
        not allow_pending
        and file.ai_jobs.filter(
            type=AiJobTypeChoices.TRANSCRIPT, status=AiJobStatusChoices.PENDING
        ).exists()
    ):
        raise TranscriptionAlreadyPending(
            "Cannot retry when there is a pending job already."
        )
    validation = file.latest_audio_job
    _validate_transcription_audio(file, validation)
    if participant_count is _USE_FILE_PARTICIPANT_COUNT:
        participant_count = file.participant_count
    return AiFileJob.objects.create(
        file=file,
        type=AiJobTypeChoices.TRANSCRIPT,
        status=AiJobStatusChoices.PENDING,
        language=file.language if language is None else language,
        participant_count=participant_count,
        validated_audio_job=validation,
    )


def _reserve_transcription_audio(ai_job):
    """Charge each submission once, serializing admissions for the same user."""
    if TranscriptionUsage.objects.filter(ai_job_id=ai_job.pk).exists():
        return True

    file = ai_job.file
    duration = file.duration_seconds
    if duration is None or duration <= 0:
        ai_job.mark_failed()
        return False

    # Serialize this user's quota admissions without blocking user row updates.
    acquire_transaction_lock(f"transcription-quota:{file.creator_id}")
    now = timezone.now()
    used_seconds = (
        TranscriptionUsage.objects.filter(
            user_id=file.creator_id,
            ignored=False,
            submitted_at__gt=now - timedelta(hours=24),
            submitted_at__lte=now,
        ).aggregate(total=Sum("duration_seconds"))["total"]
        or 0
    )
    limit_seconds = settings.RATE_LIMIT_AI_TRANSCRIPTION_AUDIO_HOURS_PER_24H * 3600
    if used_seconds + duration > limit_seconds:
        ai_job.mark_failed(AiJobFailureReasonChoices.RATE_LIMIT_TRANSCRIPTION_EXCEEDED)
        return False

    TranscriptionUsage.objects.create(
        user_id=file.creator_id,
        ai_job_id=ai_job.pk,
        submitted_at=now,
        duration_seconds=duration,
    )
    return True


def _transcription_route(job):
    """Choose a route once; retries and fallback use the persisted decision."""
    if job.transcription_route:
        return job.transcription_route
    if (
        settings.EXPERIMENTAL_DIRECT_TRANSCRIPTION
        or analytics.is_user_feature_flag_enabled(
            job.file.creator,
            analytics.UserFeatureFlag.EXPERIMENTAL_DIRECT_TRANSCRIPTION,
        )
    ):
        return TranscriptionRoute.DIRECT
    return TranscriptionRoute.STANDARD


@transaction.atomic
def _queue_direct_transcription(job):
    """Publish under the routing lock so the worker reads the committed route."""
    # Roll back the route on broker errors while retaining the quota reservation.
    job.transcription_route = TranscriptionRoute.DIRECT
    job.save(update_fields=["transcription_route", "updated_at"])
    try:
        task = app.signature(
            DIRECT_TRANSCRIPTION_TASK,
            args=(str(job.pk), time()),
            queue=TRANSCRIPTION_QUEUE,
        ).apply_async()
    except KombuError:
        audit_direct_transcription(
            job, "enqueue", outcome=audit.Outcome.FAILURE, error="broker_error"
        )
        # A broker outage should retry submission without changing the route.
        raise RetryableHTTPError("Direct transcription enqueue failed") from None

    def report_enqueue():
        audit_direct_transcription(job, "enqueue", task_id=task.id)
        transcription_service.capture(
            job, analytics.AnalyticsEvent.TRANSCRIPT_REQUEST, task.id
        )

    transaction.on_commit(report_enqueue, robust=True)


def _admit_transcription(job, route):
    """Apply the same audio and quota checks to both routes."""
    try:
        _validate_transcription_audio(job.file, job.validated_audio_job)
    except ValueError:
        if route == TranscriptionRoute.DIRECT:
            audit_direct_transcription(
                job, "admit", outcome=audit.Outcome.DENIED, error="audio_unavailable"
            )
        raise
    if not _duration_is_allowed(job.file):
        job.mark_failed(AiJobFailureReasonChoices.AUDIO_TOO_LONG)
        logger.warning("File duration exceeds maximum allowed")
    elif _reserve_transcription_audio(job):
        return True

    if route == TranscriptionRoute.DIRECT:
        audit_direct_transcription(
            job, "admit", outcome=audit.Outcome.DENIED, error=job.failure_reason
        )
    return False


# Build retry options separately for each task: Celery mutates the nested
# ``retry_kwargs`` dictionary when it computes a backoff countdown.
@app.task(
    queue=BACKEND_QUEUE,
    **build_retry_task_options(autoretry_for=(RetryableHTTPError,)),
)
def call_transcribe_service(ai_job_id):
    """Submit a reserved job, preserving its input and identity across retries."""
    error = None
    submit_url = settings.AI_SERVICE_URL + "async-jobs/transcribe/"
    request_id = None
    with transaction.atomic():
        try:
            ai_job = (
                AiFileJob.objects.select_for_update(of=("self",))
                .select_related("file__creator", "validated_audio_job__source_job")
                .get(pk=ai_job_id, type=AiJobTypeChoices.TRANSCRIPT)
            )
        except AiFileJob.DoesNotExist:
            logger.error("Transcript job %s does not exist", ai_job_id)
            return None

        if (
            ai_job.remote_job_id is not None
            or ai_job.status != AiJobStatusChoices.PENDING
            or ai_job.transcription_route == TranscriptionRoute.DIRECT
        ):
            return ai_job.id

        file = ai_job.file
        validation = ai_job.validated_audio_job
        submission_started_at = perf_counter_ns()
        try:
            route = _transcription_route(ai_job)
            if not _admit_transcription(ai_job, route):
                return ai_job.id

            if route == TranscriptionRoute.DIRECT:
                _queue_direct_transcription(ai_job)
                return ai_job.id

            if not ai_job.transcription_route:
                ai_job.transcription_route = route
                ai_job.save(update_fields=["transcription_route", "updated_at"])
            source_url = generate_download_object_url(
                validation.source_job.output_object,
                expires_in=60 * 60 * 24,
                override_domain=False,
            )
            request_id = outbound_request_id()
            # Omit the hint for legacy recordings and when the user skipped it.
            diarization = (
                {"diarization_num_speakers": ai_job.participant_count}
                if ai_job.participant_count is not None
                else {}
            )
            response = session.post(
                submit_url,
                json={
                    "user_sub": file.creator.sub,
                    "user_email": file.creator.email,
                    "language": ai_job.language,
                    "cloud_storage_url": source_url,
                    **diarization,
                },
                headers={
                    "Authorization": f"Bearer {settings.AI_SERVICE_API_KEY}",
                    "X-Request-ID": request_id,
                },
                timeout=10,
                stream=True,
            )
            remote_job_id = json.loads(
                read_response(
                    response,
                    settings.PAYLOAD_SERVICE_RESPONSE_MAX_BYTES,
                    check_status=True,
                )
            )["job_id"]
            if not isinstance(remote_job_id, str) or not remote_job_id:
                raise ValueError("Transcription service returned an invalid job ID")
        except (
            requests_lib.RequestException,
            RetryableHTTPError,
            ValueError,
            KeyError,
            TypeError,
            RuntimeError,
        ) as exc:
            if request_id is not None:
                log_service_call(
                    "ai_service.transcript.submit",
                    file,
                    submit_url,
                    "summary",
                    request_id=request_id,
                    duration=perf_counter_ns() - submission_started_at,
                    outcome=audit.Outcome.FAILURE,
                    ai_job_id=str(ai_job.pk),
                    job_type=ai_job.type,
                )
            error = exc
            if isinstance(exc, requests_lib.RequestException):
                error = safe_request_error(
                    exc, "Transcription submission failed", submit_url
                )
            if (
                not isinstance(error, RetryableHTTPError)
                or call_transcribe_service.request.retries
                >= call_transcribe_service.retry_kwargs["max_retries"]
            ):
                ai_job.mark_failed()
            logger.error(
                "Submitting transcript job %s failed (%s)",
                ai_job.id,
                type(exc).__name__,
            )
        else:
            ai_job.remote_job_id = remote_job_id
            ai_job.save(update_fields=["remote_job_id", "updated_at"])
            log_service_call(
                "ai_service.transcript.submit",
                file,
                submit_url,
                "summary",
                request_id=request_id,
                duration=perf_counter_ns() - submission_started_at,
                summary_job_id=remote_job_id,
                ai_job_id=str(ai_job.pk),
                job_type=ai_job.type,
            )
            logger.info("Transcription job submitted for file %s", file.id)

    # Commit terminal failure before raising; autoretry runs outside the job lock.
    if error is not None:
        raise error
    return ai_job.id


def _post_summary_job(ai_summary_job: AiFileJob, transcript: WhisperXResponse) -> str:
    """Return the accepted remote job ID and audit the submission attempt."""
    file = ai_summary_job.file
    summary_url = settings.AI_SERVICE_URL + "async-jobs/summarize/"
    summary_job_id = None
    request_id = outbound_request_id()
    submission_started_at = perf_counter_ns()
    try:
        summary_response = session.post(
            summary_url,
            json={
                "user_sub": file.creator.sub,
                "user_email": file.creator.email,
                "language": ai_summary_job.language,
                "content": format_transcript(transcript),
            },
            headers={
                "Authorization": f"Bearer {settings.AI_SERVICE_API_KEY}",
                "X-Request-ID": request_id,
            },
            timeout=10,
            stream=True,
        )
        job_id = json.loads(
            read_response(
                summary_response,
                settings.PAYLOAD_SERVICE_RESPONSE_MAX_BYTES,
                check_status=True,
            )
        )["job_id"]
        if not isinstance(job_id, str) or not job_id:
            raise ValueError("Invalid summary job ID")
        summary_job_id = job_id
        return job_id
    except requests_lib.RequestException as exc:
        raise safe_request_error(
            exc, "Creating summary job failed", summary_url
        ) from None
    finally:
        log_service_call(
            "ai_service.summary.submit",
            file,
            summary_url,
            "summary",
            request_id=request_id,
            duration=perf_counter_ns() - submission_started_at,
            summary_job_id=summary_job_id,
            ai_job_id=str(ai_summary_job.pk),
            job_type=ai_summary_job.type,
            outcome=audit.Outcome.SUCCESS if summary_job_id else audit.Outcome.FAILURE,
        )


def _read_summary_transcript(transcript_job: AiFileJob) -> WhisperXResponse:
    """Read the stored result and sanitize transient S3 failures for Celery."""
    result = transcript_job.result_object
    try:
        content = read_stored_result(
            get_storage_for_object(result), result.key, transcript_job.type
        )
    except ClientError as exc:
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        code = exc.response.get("Error", {}).get("Code")
        # S3-compatible services can report timeouts and throttling with HTTP 400.
        if code not in {
            "RequestTimeout",
            "RequestTimeoutException",
            "SlowDown",
            "Throttling",
            "ThrottlingException",
        } and not is_retryable_http_status(status):
            raise
        raise RetryableHTTPError(
            "Summary transcript read failed",
            error_type=type(exc).__name__,
            status=status,
        ) from None
    except (
        ConnectionClosedError,
        ConnectTimeoutError,
        EndpointConnectionError,
        IncompleteReadError,
        ReadTimeoutError,
        ResponseStreamingError,
    ) as exc:
        raise RetryableHTTPError(
            "Summary transcript read failed", error_type=type(exc).__name__
        ) from None
    return _parse_transcript(content)


@app.task(
    queue=BACKEND_QUEUE,
    **build_retry_task_options(autoretry_for=(RetryableHTTPError,)),
)
def submit_summary_job(
    summary_job_id: UUID | str, transcript_job_id: UUID | str
) -> None:
    """Submit a pending summary using the committed transcript on every attempt."""
    error = None
    with transaction.atomic():
        # Serialize submissions for this job and skip deliveries after local acceptance.
        summary_job = (
            AiFileJob.objects.select_for_update(of=("self",))
            .select_related("file__creator")
            .filter(
                pk=summary_job_id,
                type=AiJobTypeChoices.SUMMARIZE,
                status=AiJobStatusChoices.PENDING,
                remote_job_id__isnull=True,
            )
            .first()
        )
        if summary_job is None:
            return

        try:
            transcript_job = AiFileJob.objects.select_related("result_object").get(
                pk=transcript_job_id,
                file_id=summary_job.file_id,
                type=AiJobTypeChoices.TRANSCRIPT,
                status=AiJobStatusChoices.SUCCESS,
            )
            transcript = _read_summary_transcript(transcript_job)
            summary_job.remote_job_id = _post_summary_job(summary_job, transcript)
        except RedactedHTTPError as exc:
            error = exc
        except PayloadLimitExceeded as exc:
            error = exc
        except ValueError, KeyError, TypeError:
            error = ValueError("Invalid summary service response")
        except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            # Upstream errors can include the submitted transcript.
            error = RuntimeError("Creating summary job failed")
        else:
            summary_job.save(update_fields=["remote_job_id", "updated_at"])
            return

        if not isinstance(error, RetryableHTTPError) or (
            submit_summary_job.request.retries
            >= submit_summary_job.retry_kwargs["max_retries"]
        ):
            summary_job.mark_failed()

    # Commit terminal failure before Celery handles the exception.
    raise error from None


def _complete_ai_job(
    job_id, content, *, request_id, started_at_ns, transcription_model=""
):
    """Publish a pending job under lock and record the model for direct results.

    Return False if the job is terminal or a direct attempt already fell back.
    Audit success on commit and publication errors after rollback, then re-raise.
    """
    audit_fields = None
    try:
        with transaction.atomic():
            job = (
                AiFileJob.objects.select_for_update()
                .filter(pk=job_id, status=AiJobStatusChoices.PENDING)
                .first()
            )
            if job is None or (
                transcription_model
                and job.transcription_route != TranscriptionRoute.DIRECT
            ):
                return False
            # Capture fields before writes so auditing needs no queries after rollback.
            audit_fields = _result_publication_audit_fields(
                job, request_id, method="POST" if transcription_model else "GET"
            )
            content_type = (
                "application/json"
                if job.type == AiJobTypeChoices.TRANSCRIPT
                else "text/plain"
            )
            store_result(job.result_object, content, content_type)
            job.status = AiJobStatusChoices.SUCCESS
            job.failure_reason = ""
            update_fields = ["status", "failure_reason", "updated_at"]
            if transcription_model:
                job.transcription_model = transcription_model
                update_fields.append("transcription_model")
            job.save(update_fields=update_fields)
            transaction.on_commit(
                lambda: _audit_result_publication(audit_fields, started_at_ns),
                robust=True,
            )
    except Exception as exc:
        if audit_fields is not None:
            _audit_result_publication(audit_fields, started_at_ns, type(exc).__name__)
        raise
    return True


def _result_publication_audit_fields(job, request_id, *, method="GET"):
    """Snapshot the request, file target, and job identifiers for the audit event."""
    return {
        "request": audit.RequestContext(
            request_id=request_id, method=method if request_id else None
        ),
        "target": file_target(job.file),
        "ai_job_id": str(job.pk),
        "summary_job_id": job.remote_job_id,
        "job_type": job.type,
    }


def _audit_result_publication(fields, started_at_ns, error_type=None):
    """Audit result processing with elapsed nanoseconds from the worker."""
    audit.log(
        f"file.ai_job.{fields['job_type']}.result.store",
        outcome=audit.Outcome.FAILURE if error_type else audit.Outcome.SUCCESS,
        error_type=error_type,
        duration=perf_counter_ns() - started_at_ns,
        **fields,
    )


def _handle_result_download_error(
    task: Task,
    job: AiFileJob,
    request_id: str,
    started_at_ns: int,
    error: Exception,
) -> None:
    """Audit the attempt and fail the pending job when there will be no retry."""
    _audit_result_publication(
        _result_publication_audit_fields(job, request_id),
        started_at_ns,
        error_type=error.error_type
        if isinstance(error, RedactedHTTPError)
        else type(error).__name__,
    )
    if not isinstance(error, RetryableHTTPError) or (
        task.request.retries >= task.retry_kwargs["max_retries"]
    ):
        job.mark_failed()


@app.task(
    queue=BACKEND_QUEUE,
    **build_retry_task_options(autoretry_for=(RetryableHTTPError,)),
)
def handle_transcript_received(remote_job_id, url: str | None):
    """
    Store the transcript and call the summarize service for a given file.
    """
    ai_transcript_job = AiFileJob.objects.filter(
        remote_job_id=remote_job_id,
        type=AiJobTypeChoices.TRANSCRIPT,
        status=AiJobStatusChoices.PENDING,
    ).first()
    if not ai_transcript_job:
        logger.warning("No AI file job found for job ID: %s", remote_job_id)
        return

    file = ai_transcript_job.file

    logger.info(
        "Storing transcript for file %s & url %r",
        file.id,
        redact_url(url),
    )
    request_id = outbound_request_id() if url is not None else None
    processing_started_at = perf_counter_ns()
    try:
        if url is None:
            content = json.dumps({"segments": [], "word_segments": []}).encode("utf-8")
        else:
            content = read_response(
                lambda: fetch_external_source(session, url, request_id=request_id),
                result_limit("transcript"),
                download_url=url,
            )
        transcript = _parse_transcript(content)
    except (ValueError, TypeError, RedactedHTTPError) as exc:
        _handle_result_download_error(
            handle_transcript_received,
            ai_transcript_job,
            request_id,
            processing_started_at,
            exc,
        )
        raise

    if not _complete_ai_job(
        ai_transcript_job.pk,
        content,
        request_id=request_id,
        started_at_ns=processing_started_at,
    ):
        return
    logger.info(
        "Transcript stored for file %s & url %r",
        file.id,
        redact_url(url),
    )

    _after_transcript_stored(ai_transcript_job, transcript, content)


def _after_transcript_stored(ai_transcript_job, transcript, content):
    """Run the usual Dictaphone follow-ups for either transcription route."""
    file = ai_transcript_job.file
    analytics.capture_event(
        analytics.AnalyticsEvent.TRANSCRIPT_GENERATION_SUCCESS,
        user=ai_transcript_job.file.creator,
        properties={
            "generation_time_seconds": (
                timezone.now() - ai_transcript_job.created_at
            ).total_seconds(),
            "ai_file_job_id": ai_transcript_job.id,
            "language": ai_transcript_job.language,
            "file_id": ai_transcript_job.file.id,
            "transcript_size": len(content),
            "file_duration_seconds": ai_transcript_job.file.duration_seconds,
        },
    )

    profile = get_profile_for_email(file.creator.email)
    if profile.auto_create_in_docs:
        create_document_in_docs.apply_async(args=[ai_transcript_job.id])

    if not transcript.segments and not transcript.word_segments:
        logger.info("Transcript is empty, skipping summary")
    elif settings.AI_SUMMARY_ENABLED:
        ai_summary_job = AiFileJob.objects.create(
            remote_job_id=None,
            file=file,
            type=AiJobTypeChoices.SUMMARIZE,
            status=AiJobStatusChoices.PENDING,
            language=ai_transcript_job.language,
        )
        # If publishing exhausts its retries, the summary stays pending.
        # Transcript redelivery skips the completed job, so it cannot enqueue the summary again.
        submit_summary_job.apply_async(args=[ai_summary_job.pk, ai_transcript_job.pk])

    if profile.send_notification_email:
        send_transcription_ready_email.apply_async(
            args=[ai_transcript_job.id],
        )


@app.task(
    queue=BACKEND_QUEUE,
    **build_retry_task_options(autoretry_for=(RetryableHTTPError,)),
)
def store_summary(remote_job_id, url):
    """
    Store the summary of a given file.
    """
    ai_summary_job = AiFileJob.objects.filter(
        remote_job_id=remote_job_id,
        type=AiJobTypeChoices.SUMMARIZE,
        status=AiJobStatusChoices.PENDING,
    ).first()
    if not ai_summary_job:
        logger.warning("No AI file job found for job ID: %s", remote_job_id)
        return

    file = ai_summary_job.file

    logger.info("Storing summary for file %s & url %r", file.id, redact_url(url))
    request_id = outbound_request_id()
    processing_started_at = perf_counter_ns()
    try:
        content = read_response(
            lambda: fetch_external_source(session, url, request_id=request_id),
            result_limit("summary"),
            download_url=url,
        )
        try:
            content.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("Invalid summary data") from None
    except (ValueError, RedactedHTTPError) as exc:
        _handle_result_download_error(
            store_summary, ai_summary_job, request_id, processing_started_at, exc
        )
        raise

    if _complete_ai_job(
        ai_summary_job.pk,
        content,
        request_id=request_id,
        started_at_ns=processing_started_at,
    ):
        logger.info("Summary stored for file %s & url %r", file.id, redact_url(url))


def _post_document_to_docs(
    ai_job: AiFileJob, url: str, request_id: str
) -> requests_lib.Response:
    """Submit the transcript and return the open response for the caller to close."""
    file = ai_job.file
    creator = file.creator
    return session.post(
        url,
        json={
            "title": file.title,
            "content": ai_job.to_markdown(creator.language),
            "email": creator.email,
            "sub": creator.sub,
            "send_notification_email": True,
        },
        headers={
            "Authorization": f"Bearer {settings.DOCS_SERVER_TO_SERVER_API_KEY}",
            "X-Request-ID": request_id,
        },
        timeout=(20, 3 * 60),
        stream=True,
    )


@app.task(
    queue=BACKEND_QUEUE,
    **build_retry_task_options(autoretry_for=(RetryableHTTPError,)),
)
def create_document_in_docs(ai_job_id):
    """Claim the transcript, create its Docs document, and save the link."""
    jobs = AiFileJob.objects.filter(pk=ai_job_id, type=AiJobTypeChoices.TRANSCRIPT)
    ai_job = jobs.select_related("file__creator").first()
    if ai_job is None:
        logger.warning("No AI file job found for job ID: %s", ai_job_id)
        return

    file = ai_job.file
    if ai_job.docs_app_id is not None:
        logger.info("Document already exists in Docs for file %s", file.id)
        return

    # A worker may receive a job that was queued before Docs was disabled.
    if not get_profile_for_email(file.creator.email).docs_integration_enabled:
        return

    docs_url = urljoin(settings.DOCS_BASE_URL, "/api/v1.0/documents/create-for-owner/")
    request_id = outbound_request_id()
    claimed = jobs.filter(
        docs_app_id__isnull=True, docs_creation_in_progress=False
    ).update(docs_creation_in_progress=True)
    if not claimed:
        raise DocumentCreationAlreadyInProgress(
            f"Document creation is already in progress for AI job {ai_job.id}"
        )

    response = None
    saved_docs_id = None
    failure_code = "push_failed"
    service_call_started_at = perf_counter_ns()
    try:
        response = _post_document_to_docs(ai_job, docs_url, request_id)
        if response.status_code != 201:
            logger.error(
                "Failed to create document in Docs for file %s: HTTP %s",
                file.id,
                response.status_code,
            )

        response_body = read_response(
            response, settings.PAYLOAD_SERVICE_RESPONSE_MAX_BYTES, check_status=True
        )
        docs_app_id = json.loads(response_body)["id"]
        jobs.update(docs_app_id=docs_app_id)
        saved_docs_id = docs_app_id
        logger.info(
            "Document created in Docs for file %s => %s (in docs)",
            file.id,
            docs_app_id,
        )
    except requests_lib.ReadTimeout:
        failure_code = "remote_outcome_unknown"
        logger.error(
            "Request to Docs timed out for file %s, "
            "do not considering this a failure to avoid creating multiple files on docs",
            file.id,
        )
        # Docs may have created the document before the read timed out.
        return
    except requests_lib.RequestException as exc:
        if response is not None and response.status_code == 201:
            failure_code = "response_unreadable"
            logger.error(
                "Failed to read created Docs document response for file %s, "
                "do not retry to avoid creating multiple files on docs",
                file.id,
            )
            return

        # A read failure or a gateway/server error can follow document creation.
        safe_to_replay = (
            response is None and isinstance(exc, requests_lib.ConnectTimeout)
        ) or (exc.response is not None and exc.response.status_code == 429)
        raise safe_request_error(
            exc,
            "Creating Docs document failed",
            docs_url,
            replay_safe=safe_to_replay,
        ) from None
    finally:
        jobs.update(docs_creation_in_progress=False)
        log_service_call(
            "file.ai_job.transcript.docs_integration.create",
            file,
            docs_url,
            "docs",
            request_id=request_id,
            duration=perf_counter_ns() - service_call_started_at,
            docs_id=saved_docs_id,
            ai_job_id=str(ai_job.pk),
            outcome=audit.Outcome.SUCCESS if saved_docs_id else audit.Outcome.FAILURE,
            failure_code=None if saved_docs_id else failure_code,
        )
