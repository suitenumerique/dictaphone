"""Audit fields for users and files, and context for outbound service calls."""

from dataclasses import replace
from urllib.parse import urlsplit
from uuid import uuid4

from django.conf import settings

from lasuite.future.logging import audit

from core.models import AiFileJob, File, User


def file_target(file):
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
        actor=file.creator,
        target_service=service,
        **fields,
    )


def audit_direct_transcription(job, action, *, outcome=audit.Outcome.SUCCESS, **fields):
    """Audit the worker handoff or a routing decision for a transcript."""
    audit.log(
        f"experimental.file.ai_job.transcript.direct.{action}",
        actor=job.file.creator,
        target=file_target(job.file),
        ai_job_id=str(job.pk),
        outcome=outcome,
        **fields,
    )


class FileAuditMixin(audit.AuditViewMixin):
    """Record file targets and safe validation diagnostics in DRF events."""

    def get_audit_fields(self, status_code, error=None):
        """Keep file metadata and the validation error code for the event."""
        fields = super().get_audit_fields(status_code, error)
        target = fields["target"]
        if isinstance(target, AiFileJob):
            fields["ai_job_id"] = str(target.pk)
            target = target.file
        if isinstance(target, File):
            fields["target"] = file_target(target)
        if self.get_audit_action() == "file.upload.finalize":
            if code := fields.pop("validation_error", None):
                fields["error"] = code
        return fields
