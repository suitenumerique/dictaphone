"""Purge deleted files."""

from django.db.models import Q

from core.configuration import filter_files_by_policy_cutoff
from core.management.auditing import FilePurgeCommand
from core.models import File
from core.tasks.file import process_file_deletion


class Command(FilePurgeCommand):
    """
    Purge deleted files (object storage and database object):
    - files marked as hard deleted in database
    - files marked as soft deleted and for which the trashbin retention period has expired
    """

    help = "Purge deleted files"

    def handle(self, *args, **options):
        """Browse purgeable files and queue them through the file deletion task."""

        purgeable = filter_files_by_policy_cutoff(
            File.objects.filter(hard_deleted_at__isnull=True),
            policy="trashbin",
            include_grace_period=True,
        )
        files_to_purge = File.objects.filter(
            Q(hard_deleted_at__isnull=False) | Q(pk__in=purgeable.values("pk"))
        )

        self.audit_details.update(marked_for_purge=0, queued=0)
        for file in files_to_purge.select_related("creator").iterator():
            newly_marked = file.hard_deleted_at is None
            if newly_marked:
                file.hard_delete()
                self.audit_details["marked_for_purge"] += 1

            # Previously marked files may have been deleted by a user or admin.
            self.queue_file_purge(
                process_file_deletion,
                file,
                policy="trashbin" if newly_marked else None,
                scope="file",
            )
            self.audit_details["queued"] += 1

        self.stdout.write(f"Purged {self.audit_details['queued']} deleted file(s).")
