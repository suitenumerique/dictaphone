"""Purge transcription usage history beyond the configured retention period."""

from datetime import timedelta

from django.conf import settings
from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone

from lasuite.future.logging.audit.management import AuditedCommand

from core.models import TranscriptionUsage


class Command(AuditedCommand):
    """Delete expired ledger entries in bounded batches, preserving recent quota."""

    help = "Purge transcription usage older than TRANSCRIPTION_USAGE_RETENTION_DAYS"

    def add_arguments(self, parser):
        parser.add_argument(
            "--batch-size",
            type=int,
            default=1000,
            help="Rows per batch (default: 1000)",
        )

    def handle(self, *args, **options):
        days = settings.TRANSCRIPTION_USAGE_RETENTION_DAYS
        if days < 1:
            raise CommandError("TRANSCRIPTION_USAGE_RETENTION_DAYS must be at least 1.")
        batch_size = options["batch_size"]
        if batch_size < 1:
            raise CommandError("--batch-size must be at least 1.")

        cutoff = timezone.now() - timedelta(days=days)
        expired = TranscriptionUsage.objects.filter(submitted_at__lt=cutoff)
        self.audit_details.update(retention_days=days, deleted=0)
        while True:
            with transaction.atomic():
                # Attribute only rows this run deleted, even during concurrent purges.
                ids = list(
                    expired.order_by("submitted_at", "pk")
                    .select_for_update()
                    .values_list("pk", flat=True)[:batch_size]
                )
                if not ids:
                    break
                deleted, _ = expired.filter(pk__in=ids).delete()
                self.audit_details["deleted"] += deleted
                for usage_id in ids:
                    self.audit_event(
                        "transcription.usage.purge",
                        target={"id": str(usage_id), "sub_type": "transcriptionusage"},
                        after_commit=True,
                    )

        self.stdout.write(
            f"Purged {self.audit_details['deleted']} transcription usage record(s)."
        )
