"""Batch file retention transitions made by management commands."""

from django.db import transaction


def mark_retention_pending(files, state, *, policy, audit_event):
    """Mark and audit only the rows this run actually transitions."""
    count = 0
    files = files.exclude(lifecycle_state=state)
    while True:
        # Lock only one batch and recheck eligibility before updating. This
        # prevents concurrent commands from auditing the same transition.
        with transaction.atomic():
            ids = list(
                files.order_by("pk")
                .select_for_update(no_key=True)
                .values_list("pk", flat=True)[:1000]
            )
            if not ids:
                return count
            count += files.filter(pk__in=ids).update(lifecycle_state=state)
            for file_id in ids:
                audit_event(
                    "file.retention.pending",
                    target={"id": str(file_id), "sub_type": "file"},
                    policy=policy,
                    state=state,
                    after_commit=True,
                )
