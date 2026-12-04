"""Shared file fields for backend audit events."""

from lasuite.future.logging import audit

from core.models import File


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


class FileAuditMixin(audit.AuditViewMixin):
    """Record file targets and safe validation diagnostics in DRF events."""

    def get_audit_fields(self, status_code, error=None):
        """Keep file metadata and the validation error code for the event."""
        fields = super().get_audit_fields(status_code, error)
        target = fields["target"]
        if isinstance(target, File):
            fields["target"] = file_target(target)
        if self.get_audit_action() == "file.upload.finalize":
            if code := fields.pop("validation_error", None):
                fields["error"] = code
        return fields
