"""Django admin forms and audited writes for experimental transcription prompts."""

from copy import copy
from typing import Any

from django import forms
from django.contrib import admin
from django.contrib.admin.models import LogEntry
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, router
from django.db.models import Model
from django.http import HttpRequest, HttpResponse
from django.utils.translation import gettext_lazy as _

from lasuite.future.logging import audit
from lasuite.future.logging.audit.admin import (
    AdminVerb,
    AuditedModelAdminMixin,
    _log_admin_write,
    category_for,
    types_for,
)

from . import models


class TranscriptionPromptAuditMixin(AuditedModelAdminMixin):
    """Name prompt events at the shared admin write hook."""

    audit_prefix: str

    def audit_write(  # pylint: disable=too-many-arguments
        self,
        request: HttpRequest,
        verb: AdminVerb,
        obj: Model,
        diff: dict[str, Any] | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        """Use the shared commit and failure handling with the prompt event name."""
        _log_admin_write(
            f"{self.audit_prefix}.{verb}",
            request=request,
            using=router.db_for_write(type(obj), instance=obj),
            error=error,
            category=category_for(type(obj)),
            types=types_for(type(obj), verb),
            target=copy(obj),
            **(diff or {}),
        )


class TranscriptionPromptAdmin(TranscriptionPromptAuditMixin, admin.ModelAdmin):
    """Manage prompts for the experimental direct transcription service."""

    audit_prefix = "admin.transcription_prompt"
    list_display = ("name", "is_default")
    list_filter = ("is_default",)
    search_fields = ("name",)

    def save_model(
        self,
        request: HttpRequest,
        obj: models.TranscriptionPrompt,
        form: forms.ModelForm,
        change: bool,
    ) -> None:
        """Audit database failures as well as committed form writes."""
        try:
            super().save_model(request, obj, form, change)
        except DatabaseError as error:
            self.audit_write(
                request,
                AdminVerb.UPDATE if change else AdminVerb.CREATE,
                obj,
                error=error,
            )
            raise


class TranscriptionPromptAssignmentForm(forms.ModelForm):
    """Allow an add form to replace an assignment for the selected target."""

    class Meta:
        model = models.TranscriptionPromptAssignment
        fields = ("prompt", "user", "domain")

    def validate_unique(self) -> None:
        """Let the add handler reuse an existing target under a database lock."""
        if self.instance.pk is not None:
            super().validate_unique()


class TranscriptionPromptAssignmentAdmin(
    TranscriptionPromptAuditMixin, admin.ModelAdmin
):
    """Manage the current prompt for each user or exact email domain."""

    audit_prefix = "admin.transcription_prompt_assignment"
    form = TranscriptionPromptAssignmentForm
    autocomplete_fields = ("user", "prompt")
    list_display = ("user", "domain", "prompt")
    list_select_related = ("user", "prompt")
    search_fields = ("user__email", "domain", "prompt__name")

    def get_readonly_fields(
        self,
        request: HttpRequest,
        obj: models.TranscriptionPromptAssignment | None = None,
    ) -> tuple[str, ...]:
        """Keep the target stable when editing the prompt on an existing assignment."""
        return ("user", "domain") if obj is not None else ()

    def save_model(
        self,
        request: HttpRequest,
        obj: models.TranscriptionPromptAssignment,
        form: forms.ModelForm,
        change: bool,
    ) -> None:
        """Save the prompt under Django's change-form transaction."""
        verb = AdminVerb.UPDATE if change else AdminVerb.CREATE
        try:
            if change:
                obj.save(update_fields=("prompt",))
                return

            # The unique target fields arbitrate concurrent inserts. An existing row
            # stays locked until this request either replaces it or rolls back.
            assignment, created = self.model.objects.select_for_update().get_or_create(
                user_id=obj.user_id,
                domain=obj.domain,
                defaults={"prompt": obj.prompt},
            )
            obj.pk = assignment.pk
            if created:
                return
            verb = AdminVerb.UPDATE
            if not self.has_change_permission(request, assignment):
                audit.log(
                    f"{self.audit_prefix}.{verb}",
                    request=request,
                    target=assignment,
                    outcome=audit.Outcome.DENIED,
                    reason=audit.Reason.PERMISSION_DENIED,
                )
                raise PermissionDenied
            assignment.prompt = obj.prompt
            assignment.save(update_fields=("prompt",))
            request.transcription_prompt_assignment_replaced = True
        except DatabaseError as error:
            self.audit_write(request, verb, obj, error=error)
            raise

    def log_addition(
        self,
        request: HttpRequest,
        obj: models.TranscriptionPromptAssignment,
        message: str | list[dict],
    ) -> LogEntry:
        """Log an add submission as a change when it replaced an assignment."""
        if getattr(request, "transcription_prompt_assignment_replaced", False):
            return self.log_change(request, obj, _("Replaced the assigned prompt."))
        return super().log_addition(request, obj, message)

    def response_add(
        self,
        request: HttpRequest,
        obj: models.TranscriptionPromptAssignment,
        post_url_continue: str | None = None,
    ) -> HttpResponse:
        """Use the change confirmation when the target already had an assignment."""
        if getattr(request, "transcription_prompt_assignment_replaced", False):
            return self.response_change(request, obj)
        return super().response_add(request, obj, post_url_continue)


def register(site: admin.AdminSite) -> None:
    """Expose prompt configuration on the project's Django admin site."""
    site.register(models.TranscriptionPrompt, TranscriptionPromptAdmin)
    site.register(
        models.TranscriptionPromptAssignment, TranscriptionPromptAssignmentAdmin
    )
