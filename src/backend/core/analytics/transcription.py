"""Analytics for committed transcript generation outcomes."""

from functools import partial

from django.db import transaction
from django.utils import timezone

from core import analytics
from core.models import AiFileJob


def capture_transcript_generation_success(job: AiFileJob, transcript_size: int) -> None:
    """Report a published transcript once the successful state commits."""
    file = job.file
    transaction.on_commit(
        partial(
            analytics.capture_event,
            analytics.AnalyticsEvent.TRANSCRIPT_GENERATION_SUCCESS,
            user=file.creator,
            properties={
                "generation_time_seconds": (
                    timezone.now() - job.created_at
                ).total_seconds(),
                "ai_file_job_id": job.pk,
                "language": job.language,
                "file_id": file.pk,
                "transcript_size": transcript_size,
                "file_duration_seconds": file.duration_seconds,
            },
        ),
        robust=True,
    )


def capture_transcript_generation_failure(job: AiFileJob, error_code: str) -> None:
    """Report a job's terminal failure once the failed state commits."""
    transaction.on_commit(
        partial(
            analytics.capture_event,
            analytics.AnalyticsEvent.TRANSCRIPT_GENERATION_FAILURE,
            user=job.file.creator,
            properties={
                "generation_time_seconds": (
                    timezone.now() - job.created_at
                ).total_seconds(),
                "ai_file_job_id": job.pk,
                "file_id": job.file_id,
                "error_code": error_code,
            },
        ),
        robust=True,
    )
