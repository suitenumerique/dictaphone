"""Audit events for Dictaphone's admin account merges."""

from functools import partial

from django.db import transaction

from lasuite.future.logging import audit
from lasuite.future.logging.audit.admin import AuditedModelAdminMixin


class UserMergeAuditMixin(AuditedModelAdminMixin):
    """Audit Dictaphone's account merge action alongside regular admin writes."""

    @staticmethod
    def _audit_merge(request, source_id, target_id, failure_code=None):
        """Correlate the merge with both accounts without copying profile fields."""
        audit.log(
            "admin.user.merge",
            request=request,
            user_target={"id": str(target_id)},
            source_user_id=str(source_id),
            outcome=audit.Outcome.FAILURE if failure_code else audit.Outcome.SUCCESS,
            failure_code=failure_code,
        )

    def _audit_merge_on_commit(self, request, source_id, target_id):
        """Only report the merge after ownership changes and deletion commit."""
        transaction.on_commit(
            partial(self._audit_merge, request, source_id, target_id), robust=True
        )

    @staticmethod
    def _audit_merge_denied(request):
        """Record a permission refusal without reading submitted account IDs."""
        audit.log(
            "admin.user.merge",
            request=request,
            outcome=audit.Outcome.DENIED,
            reason=audit.Reason.PERMISSION_DENIED,
        )
