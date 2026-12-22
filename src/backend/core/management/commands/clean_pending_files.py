"""Clean stale pending files that were never fully uploaded."""

from datetime import timedelta

from django.utils import timezone

from lasuite.future.logging.audit.management import AuditedCommand

from core.auditing import user_audit_actor
from core.models import File, FileUploadStateChoices
from core.tasks.file import process_file_deletion


class Command(AuditedCommand):
    """Remove pending files older than a given threshold."""

    help = "Delete pending files that have been stuck for too long"

    def add_arguments(self, parser):
        parser.add_argument(
            "--hours",
            type=int,
            default=48,
            help="Age threshold in hours (default: 48)",
        )

    def handle(self, *args, **options):
        self.audit_details.update(age_hours=options["hours"], processed=0)
        threshold = timezone.now() - timedelta(hours=options["hours"])

        files = File.objects.filter(
            upload_state=FileUploadStateChoices.PENDING,
            created_at__lt=threshold,
            hard_deleted_at__isnull=True,
        )

        for file in files.select_related("creator").iterator():
            target = {"id": str(file.pk), "sub_type": "file"}
            user_target = user_audit_actor(file.creator)
            try:
                file.soft_delete()
                file.hard_delete()
                process_file_deletion(file.id, audit_context=self.audit_context)
            except Exception as exc:
                self.audit_event(
                    "file.pending.cleanup",
                    target=target,
                    user_target=user_target,
                    error_type=type(exc).__name__,
                )
                raise
            self.audit_event(
                "file.pending.cleanup", target=target, user_target=user_target
            )
            self.audit_details["processed"] += 1

        self.stdout.write(
            f"Cleaned {self.audit_details['processed']} stale pending file(s)."
        )
