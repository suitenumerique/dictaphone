"""Delete original file data after retention + grace period."""

from core.configuration import filter_files_by_policy_cutoff
from core.management.auditing import FilePurgeCommand
from core.management.retention import mark_retention_pending
from core.models import (
    File,
    FileLifecycleStateChoices,
)
from core.tasks.file import process_original_file_data_deletion


class Command(FilePurgeCommand):
    """Lifecycle command for original file data deletion."""

    help = "Delete original file data after retention + grace period."

    def handle(self, *args, **options):
        pending_count = mark_retention_pending(
            filter_files_by_policy_cutoff(
                File.objects.filter(
                    hard_deleted_at__isnull=True,
                    lifecycle_state=FileLifecycleStateChoices.ACTIVE,
                ),
                policy="original_file_data",
            ),
            FileLifecycleStateChoices.PENDING_ORIGINAL_DATA_DELETION,
            policy="original_file_data",
            audit_event=self.audit_event,
        )

        eligible_files = filter_files_by_policy_cutoff(
            File.objects.filter(
                hard_deleted_at__isnull=True,
                lifecycle_state=FileLifecycleStateChoices.PENDING_ORIGINAL_DATA_DELETION,
            ),
            policy="original_file_data",
            include_grace_period=True,
        ).values_list("id", named=True)

        self.audit_details.update(marked_pending=pending_count, queued=0)
        for file in eligible_files.iterator(chunk_size=100):
            self.queue_file_purge(
                process_original_file_data_deletion,
                file.id,
                policy="original_file_data",
                scope="original",
            )
            self.audit_details["queued"] += 1

        self.stdout.write(
            "Marked "
            f"{pending_count} file(s) pending original data deletion, "
            f"queued deletion for {self.audit_details['queued']} file(s)."
        )
