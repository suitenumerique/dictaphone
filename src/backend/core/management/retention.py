"""Batch file retention transitions made by management commands."""

from django.db import transaction

from core.auditing import user_audit_actor


def mark_retention_pending(files, state, *, policy, audit_event):
    """Mark and audit only the rows this run actually transitions."""
    count = 0
    files = files.exclude(lifecycle_state=state)
    while True:
        # Lock only one batch and recheck eligibility before updating. This
        # prevents concurrent commands from auditing the same transition.
        with transaction.atomic():
            batch = list(
                files.select_related("creator")
                .order_by("pk")
                .select_for_update(no_key=True, of=("self",))[:1000]
            )
            if not batch:
                return count
            count += files.filter(pk__in=[file.pk for file in batch]).update(
                lifecycle_state=state
            )
            for file in batch:
                audit_event(
                    "file.retention.pending",
                    target={"id": str(file.pk), "sub_type": "file"},
                    user_target=user_audit_actor(file.creator),
                    policy=policy,
                    state=state,
                    after_commit=True,
                )
