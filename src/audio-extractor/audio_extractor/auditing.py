"""Configure structured audit logging for the audio worker and S3 gateway."""

import logging
import os
import sys
from subprocess import TimeoutExpired
from urllib.parse import urlsplit

import requests
from lasuite.future.logging import audit

from audio_extractor.api_models import TranscodingJob, ValidationJob


def configure_audit_logging(
    *, service_name="dictaphone-audio-extractor", node_role="worker"
):
    """Send audit JSON to stdout with defaults for the service and its node role."""
    os.environ.setdefault("AUDIT_LOG_SERVICE_NAME", service_name)
    os.environ.setdefault("AUDIT_LOG_SERVICE_NODE_ROLES", node_role)
    logger = logging.getLogger(audit.AUDIT_LOGGER_NAME)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(audit.AuditJsonFormatter())
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def log_audio_job(  # noqa: PLR0913 # pylint: disable=too-many-arguments
    job: TranscodingJob | ValidationJob,
    *,
    failure: Exception | str | None = None,
    stage: str | None = None,
    download_request_id: str | None = None,
    upload_request_id: str | None = None,
    duration: int | None = None,
) -> None:
    """Audit processing time in nanoseconds and correlate source and result requests."""
    context = job.audit_context
    request = audit.RequestContext(
        request_id=download_request_id, method="GET", path=urlsplit(job.source_url).path
    )
    if isinstance(failure, Exception):
        timeout_types = (TimeoutError, TimeoutExpired, requests.Timeout)
        # Exception messages can contain signed URLs or output from media tools.
        failure = (
            "timeout"
            if isinstance(failure, timeout_types)
            or isinstance(failure.__cause__, timeout_types)
            else type(failure).__name__
        )
    audit.log(
        "file.transcode" if job.job_kind == "transcoding" else "file.validate",
        request=request,
        actor=context.actor if context else None,
        target=context.target if context else None,
        user_target=context.actor if context else None,
        outcome=audit.Outcome.FAILURE if failure else audit.Outcome.SUCCESS,
        reason=audit.Reason.INTERNAL_ERROR if failure else None,
        duration=duration,
        error=failure,
        audio_job_id=job.id,
        upload_request_id=upload_request_id,
        stage=stage,
    )
