"""Audit fields for users and files, and context for outbound service calls."""

from dataclasses import replace
from time import perf_counter_ns
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from django.conf import settings

from lasuite.future.logging import audit

from core.models import AiFileJob, File, User


def file_target(file: File) -> dict[str, Any]:
    """Return the shared file fields without looking up the underlying storage."""
    return {
        "id": str(file.pk),
        "sub_type": "file",
        "raw": {
            "filename": file.filename,
            "size": file.size,
            "mimetype": file.mimetype,
        },
    }


def user_audit_actor(user: User | None) -> dict[str, str | None] | None:
    """Describe a known user, including email and name only when enabled."""
    actor = {"id": str(user.pk), "sub": user.sub} if user else None
    if actor and settings.AUDIT_LOG_PERSONAL_DATA:
        actor.update(email=user.email, full_name=user.full_name)
    return actor


def worker_audit_fields(file):
    """Describe a file and its creator for its authenticated audio worker."""
    return {"actor": user_audit_actor(file.creator), "target": file_target(file)}


def outbound_request_id():
    """Reuse the active HTTP request ID or allocate one for this outbound call."""
    return audit.request_context().request_id or str(uuid4())


def log_service_call(action, file, url, service, *, request_id, **fields):
    """Audit the file's service call; explicit duration fields are nanoseconds."""
    context = audit.request_context()
    if context.path is None:
        context = audit.RequestContext(
            method="POST",
            path=urlsplit(url).path,
            user_agent=settings.APP_EXTERNAL_USER_AGENT,
        )
    audit.log(
        action,
        request=replace(context, request_id=request_id),
        target=file_target(file),
        user_target=file.creator,
        actor=file.creator,
        target_service=service,
        **fields,
    )


def audit_direct_transcription(
    job: AiFileJob,
    action: str,
    *,
    outcome: audit.Outcome = audit.Outcome.SUCCESS,
    **fields: Any,
) -> None:
    """Audit admission, processing, or handoff for a direct transcript job."""
    audit.log(
        f"experimental.file.ai_job.transcript.direct.{action}",
        actor=job.file.creator,
        target=file_target(job.file),
        user_target=job.file.creator,
        ai_job_id=str(job.pk),
        outcome=outcome,
        **fields,
    )


def result_publication_audit_fields(
    job: AiFileJob, request_id: str | None, *, method: str = "GET"
) -> dict[str, Any]:
    """Snapshot the request, file, owner, and job identifiers for the audit event."""
    return {
        "request": audit.RequestContext(
            request_id=request_id, method=method if request_id else None
        ),
        "target": file_target(job.file),
        "user_target": user_audit_actor(job.file.creator),
        "ai_job_id": str(job.pk),
        "summary_job_id": job.remote_job_id,
        "job_type": job.type,
    }


def audit_result_publication(
    fields: dict[str, Any], started_at_ns: int, error_type: str | None = None
) -> None:
    """Audit result processing with elapsed nanoseconds from the worker."""
    audit.log(
        f"file.ai_job.{fields['job_type']}.result.store",
        outcome=audit.Outcome.FAILURE if error_type else audit.Outcome.SUCCESS,
        error_type=error_type,
        duration=perf_counter_ns() - started_at_ns,
        **fields,
    )


class FileAuditMixin(audit.AuditViewMixin):
    """Record file targets and safe validation diagnostics in DRF events."""

    def get_audit_fields(
        self, status_code: int, error: str | None = None
    ) -> dict[str, Any]:
        """Keep file metadata, its owner, and the validation code for the event."""
        fields = super().get_audit_fields(status_code, error)
        target = fields["target"]
        if isinstance(target, AiFileJob):
            fields["ai_job_id"] = str(target.pk)
            target = target.file
        if isinstance(target, File):
            fields["target"] = file_target(target)
            fields["user_target"] = target.creator
        if self.get_audit_action() == "file.upload.finalize":
            if code := fields.pop("validation_error", None):
                fields["error"] = code
        return fields
