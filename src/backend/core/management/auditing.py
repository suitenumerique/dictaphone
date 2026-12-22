"""Dictaphone-specific retention scheduling audit events."""

from time import perf_counter_ns
from typing import Literal

from celery import Task
from lasuite.future.logging.audit.management import AuditedCommand

from core.auditing import user_audit_actor
from core.configuration import RetentionPolicy
from core.models import File


class FilePurgeCommand(AuditedCommand):
    """Audit the file cleanup tasks queued by retention commands."""

    def queue_file_purge(
        self,
        task: Task,
        file: File,
        *,
        policy: RetentionPolicy | None,
        scope: Literal["file", "original"],
    ) -> None:
        """Queue cleanup for a whole file or its original data and audit the outcome.

        Use `policy=None` when the retention policy that marked the file is unknown.
        Re-raise enqueue errors after auditing them.
        """
        started_at = perf_counter_ns()
        file_id = file.pk
        target = {"id": str(file_id), "sub_type": "file"}
        user_target = user_audit_actor(file.creator)
        subject = (
            f"Original data for file {file_id}"
            if scope == "original"
            else f"File {file_id}"
        )
        try:
            task.delay(file_id, audit_context=self.audit_context)
        except Exception as exc:
            self.audit_event(
                "file.purge.schedule",
                target=target,
                user_target=user_target,
                policy=policy,
                scope=scope,
                error_type=type(exc).__name__,
                duration=perf_counter_ns() - started_at,
                message=f"{subject} could not be queued for deletion.",
            )
            raise
        self.audit_event(
            "file.purge.schedule",
            target=target,
            user_target=user_target,
            policy=policy,
            scope=scope,
            duration=perf_counter_ns() - started_at,
            message=f"{subject} queued for deletion.",
        )
