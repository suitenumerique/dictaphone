"""
Declare and configure the models for the Dictaphone core application
# pylint: disable=too-many-lines
"""

# Registration services are imported lazily because they operate on these models.
# pylint: disable=too-many-lines,import-outside-toplevel,cyclic-import
import uuid
from logging import getLogger
from os.path import splitext
from typing import Any, List

from django.conf import settings
from django.contrib.auth import models as auth_models
from django.contrib.auth.base_user import AbstractBaseUser
from django.core import validators
from django.core.exceptions import ValidationError
from django.core.validators import DomainNameValidator, MinValueValidator
from django.db import models, transaction
from django.db.models import Case, F, OuterRef, Q, Subquery, Value, When
from django.db.models.deletion import ProtectedError
from django.db.models.signals import post_delete, pre_delete
from django.dispatch import receiver
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from celery import current_app
from timezone_field import TimeZoneField

from core.configuration import (
    filter_files_by_policy_cutoff,
    get_email_domain,
    get_profile_for_email,
    get_profile_for_file,
    normalize_email_domain,
)
from core.emails import normalize_email
from core.enums import ISO_639_1_CHOICES
from core.payloads import read_stored_result
from core.storage import get_storage_for_object
from core.utils import format_transcript_for_markdown
from core.webhook_models import WhisperXResponse

logger = getLogger(__name__)


def validate_storage_reference(owner_file_id, field, obj, kind):
    """Reject cross-file or wrong-kind artifact links before saving an owner."""
    if obj is not None and (obj.file_identifier != owner_file_id or obj.kind != kind):
        raise ValidationError(
            {field: "The storage object must match the file and kind."}
        )


def get_trashbin_cutoff(file: File):
    """Return the absolute purge deadline for a soft-deleted file."""
    return file.configuration.trashbin_purge_at


def get_original_file_data_cutoff_datetime(
    file: File, *, include_grace_period: bool = False
):
    """Return cutoff datetime for original file data availability."""
    if include_grace_period:
        return file.configuration.original_file_data_delete_at_with_grace_period
    return file.configuration.original_file_data_delete_at


class BaseModel(models.Model):
    """
    Serves as an abstract base model for other models, ensuring that records are validated
    before saving as Django doesn't do it by default.

    Includes fields common to all models: a UUID primary key and creation/update timestamps.
    """

    id = models.UUIDField(
        verbose_name=_("id"),
        help_text=_("primary key for the record as UUID"),
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
    )
    created_at = models.DateTimeField(
        verbose_name=_("created on"),
        help_text=_("date and time at which a record was created"),
        auto_now_add=True,
        editable=False,
    )
    updated_at = models.DateTimeField(
        verbose_name=_("updated on"),
        help_text=_("date and time at which a record was last updated"),
        auto_now=True,
        editable=False,
    )

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        """Call `full_clean` before saving."""
        self.full_clean()
        super().save(*args, **kwargs)


class User(AbstractBaseUser, BaseModel, auth_models.PermissionsMixin):
    """User model to work with OIDC only authentication."""

    sub_validator = validators.RegexValidator(
        regex=r"^[\w.@+-]+\Z",
        message=_(
            "Enter a valid sub. This value may contain only letters, "
            "numbers, and @/./+/-/_ characters."
        ),
    )

    sub = models.CharField(
        _("sub"),
        help_text=_(
            "Optional for pending users; required upon account activation. "
            "255 characters or fewer. Letters, numbers, and @/./+/-/_ characters only."
        ),
        max_length=255,
        unique=True,
        validators=[sub_validator],
        blank=True,
        null=True,
    )
    issuer = models.URLField("issuer", max_length=255, blank=True, null=True)
    email = models.EmailField(_("identity email address"), blank=True, null=True)

    # Unlike the "email" field which stores the email coming from the OIDC token, this field
    # stores the email used by staff users to log in to the admin site
    admin_email = models.EmailField(
        _("admin email address"), unique=True, blank=True, null=True
    )
    full_name = models.CharField(_("full name"), max_length=100, null=True, blank=True)
    short_name = models.CharField(
        _("short name"), max_length=100, null=True, blank=True
    )
    language = models.CharField(
        max_length=10,
        choices=settings.LANGUAGES,
        default=settings.LANGUAGE_CODE,
        verbose_name=_("language"),
        help_text=_("The language in which the user wants to see the interface."),
    )
    timezone = TimeZoneField(
        choices_display="WITH_GMT_OFFSET",
        use_pytz=False,
        default=settings.TIME_ZONE,
        help_text=_("The timezone in which the user wants to see times."),
    )
    is_device = models.BooleanField(
        _("device"),
        default=False,
        help_text=_("Whether the user is a device or a real user."),
    )
    is_staff = models.BooleanField(
        _("staff status"),
        default=False,
        help_text=_("Whether the user can log into this admin site."),
    )
    is_active = models.BooleanField(
        _("active"),
        default=True,
        help_text=_(
            "Whether this user should be treated as active. "
            "Unselect this instead of deleting accounts."
        ),
    )
    flag_show_mobile_app_popup = models.BooleanField(
        _("show mobile app popup"),
        default=True,
        help_text=_("Whether to show the mobile app popup to the user."),
    )

    oidc_roles = models.JSONField(default=None, null=True, blank=True, editable=False)
    organization_siret = models.CharField(
        max_length=14, blank=True, default="", editable=False
    )

    objects = auth_models.UserManager()

    USERNAME_FIELD = "admin_email"
    REQUIRED_FIELDS = []

    class Meta:
        db_table = "dictaphone_user"
        ordering = ("-created_at",)
        verbose_name = _("user")
        verbose_name_plural = _("users")

    def __str__(self):
        return self.email or self.admin_email or str(self.id)

    def save(self, *args, **kwargs):
        """Normalize the identity email before validation and saving."""
        self.email = normalize_email(self.email)
        super().save(*args, **kwargs)

    @property
    def access_status(self):
        """Distinguish unknown OIDC roles from a confirmed access restriction."""
        allowed_roles = settings.OIDC_ALLOWED_ROLES
        if not allowed_roles:
            return "allowed"
        if self.oidc_roles and any(role in allowed_roles for role in self.oidc_roles):
            return "allowed"
        if AccessBypassEmail.is_email_allowed(self.email):
            return "allowed"
        return "unknown" if self.oidc_roles is None else "restricted"

    @property
    def is_restricted(self):
        """Fail closed for processing while allowing clients to resolve unknown access."""
        return self.access_status != "allowed"

    def email_user(self, subject, message, from_email=None, **kwargs):
        """Queue an email to this user on the backend worker."""
        if not self.email:
            raise ValueError("User has no email address.")
        current_app.send_task(
            "core.tasks.mail.send_email",
            args=[subject, message, self.email],
            kwargs={"from_email": from_email, **kwargs},
        )

    def get_teams(self):
        """
        Get list of teams in which the user is, as a list of strings.
        Must be cached if retrieved remotely.
        """
        return []


class AccessBypassEmail(BaseModel):
    """Allow-list of email addresses that may use processing even without the role
    normally required by the OIDC access policy (see ``OIDC_ALLOWED_ROLES``).

    Used as a fallback in the user access policy: a user who lacks the
    required role is still granted access if their email matches an active,
    non-expired entry here.
    """

    email = models.EmailField(
        _("email address"),
        unique=True,
        help_text=_("email address allowed to bypass the role requirement"),
    )
    is_active = models.BooleanField(
        _("active"),
        default=True,
        help_text=_("inactive entries are ignored without being deleted"),
    )
    note = models.TextField(
        _("note"),
        blank=True,
        help_text=_("optional reason for granting this bypass"),
    )
    expires_at = models.DateTimeField(
        _("expires on"),
        blank=True,
        null=True,
        help_text=_("optional date after which this bypass no longer applies"),
    )

    class Meta:
        db_table = "dictaphone_access_bypass_email"
        verbose_name = _("access bypass email")
        verbose_name_plural = _("access bypass emails")
        ordering = ("-created_at",)

    def __str__(self):
        return self.email

    def save(self, *args, **kwargs):
        """Store the email in the shared normalized form."""
        self.email = normalize_email(self.email)
        super().save(*args, **kwargs)

    def clean(self):
        """Normalize before unique validation so admin forms report duplicates."""
        super().clean()
        self.email = normalize_email(self.email)

    @classmethod
    def is_email_allowed(cls, email):
        """Return True if ``email`` has an active, non-expired bypass entry."""
        if not email:
            return False
        return (
            cls.objects.filter(email=normalize_email(email), is_active=True)
            .filter(
                models.Q(expires_at__isnull=True)
                | models.Q(expires_at__gt=timezone.now())
            )
            .exists()
        )


def get_resource_roles(resource: models.Model, user: User) -> List[str]:
    """
    Get all roles assigned to a user for a specific resource, including team-based roles.

    Args:
        resource: The resource to check permissions for
        user: The user to get roles for

    Returns:
        List of role strings assigned to the user
    """
    if not user.is_authenticated:
        return []

    # Use pre-annotated roles if available from viewset optimization
    if hasattr(resource, "user_roles"):
        return resource.user_roles or []

    try:
        return list(
            resource.accesses.filter_user(user)
            .values_list("role", flat=True)
            .distinct()
        )
    except IndexError, models.ObjectDoesNotExist:
        return []


class FileUploadStateChoices(models.TextChoices):
    """Possible states of a file."""

    PENDING = "pending", _("Pending")
    ANALYZING = "analyzing", _("Analyzing")
    # Commented out for now, as we may need this when we implement the malware detection logic.
    # SUSPICIOUS = "suspicious", _("Suspicious")
    # FILE_TOO_LARGE_TO_ANALYZE = (
    #     "file_too_large_to_analyze",
    #     _("File too large to analyze"),
    # )
    READY = "ready", _("Ready")


class FileAudioExtractionStateChoices(models.TextChoices):
    """Possible states of the validated audio representation of a file."""

    PENDING_AUDIO_EXTRACTION = "pending_audio_extraction", _("Pending audio extraction")
    EXTRACTING_AUDIO = "extracting_audio", _("Extracting audio")
    EXTRACTION_DONE = "extraction_done", _("Audio extraction done")
    AUDIO_EXTRACTION_FAILED = "audio_extraction_failed", _("Audio extraction failed")


class FileLifecycleStateChoices(models.TextChoices):
    """Possible lifecycle states of a file."""

    ACTIVE = "active", _("Active")
    PENDING_ORIGINAL_DATA_DELETION = (
        "pending_original_data_deletion",
        _("Pending original data deletion"),
    )
    ORIGINAL_DATA_DELETED = "original_data_deleted", _("Original data deleted")
    PENDING_AUTO_HARD_DELETE = "pending_auto_hard_delete", _("Pending auto hard delete")


class FileSourceChoices(models.TextChoices):
    """Defines the possible source of a file."""

    UNKNOWN = "unknown", _("Unknown")
    WEB_RECORDING = "web_recording", _("Web recording")
    WEB_FILE_UPLOAD = "web_file_upload", _("Web file upload")
    MOBILE_RECORDING = "mobile_recording", _("Mobile recording")
    MOBILE_FILE_UPLOAD = "mobile_file_upload", _("Mobile file upload")


class FileQuerySet(models.QuerySet):
    """File queries with the same extraction state used by API and admin."""

    def visible_in_api(self):
        """Exclude files hidden by hard deletion or their retention deadline."""
        queryset = self.filter(hard_deleted_at__isnull=True).exclude(
            lifecycle_state=FileLifecycleStateChoices.PENDING_AUTO_HARD_DELETE
        )
        return filter_files_by_policy_cutoff(
            queryset,
            policy="file_hard_delete",
            include_grace_period=False,
            comparison="gt",
        )

    def count_for_upload_limit(self, creator):
        """Count retained uploads rather than invisible upload placeholders."""
        # Abandoned/failed pending uploads are hidden in the UI, so counting them
        # could exhaust a quota the user cannot free. Creation is already throttled so
        # security wise, this should be fine;
        # reserve a slot only at upload-ended, when leaving PENDING.
        return (
            self.visible_in_api()
            .filter(creator=creator, deleted_at__isnull=True)
            .exclude(upload_state=FileUploadStateChoices.PENDING)
            .count()
        )

    def with_audio_state(self):
        """Resolve current attempt in SQL without fetching job histories."""
        latest = AudioJob.objects.filter(file_id=OuterRef("pk")).order_by(
            "-created_at", "-id"
        )
        return self.annotate(
            playback_audio_key=Subquery(
                latest.filter(
                    mode=AudioJobModeChoices.TRANSCODING,
                    status=AudioJobStatusChoices.SUCCESS,
                ).values("output_object__key")[:1]
            ),
            playback_audio_bucket=Subquery(
                latest.filter(
                    mode=AudioJobModeChoices.TRANSCODING,
                    status=AudioJobStatusChoices.SUCCESS,
                ).values("output_object__storage_bucket_name")[:1]
            ),
            latest_audio_status=Subquery(latest.values("status")[:1]),
            latest_audio_mode=Subquery(latest.values("mode")[:1]),
        ).annotate(
            inferred_audio_state=Case(
                When(
                    latest_audio_status=AudioJobStatusChoices.PROCESSING,
                    then=Value(FileAudioExtractionStateChoices.EXTRACTING_AUDIO),
                ),
                When(
                    latest_audio_status=AudioJobStatusChoices.PENDING,
                    latest_audio_mode=AudioJobModeChoices.VALIDATION,
                    then=Value(FileAudioExtractionStateChoices.EXTRACTING_AUDIO),
                ),
                When(
                    latest_audio_status=AudioJobStatusChoices.SUCCESS,
                    latest_audio_mode=AudioJobModeChoices.VALIDATION,
                    then=Value(FileAudioExtractionStateChoices.EXTRACTION_DONE),
                ),
                When(
                    latest_audio_status__in=[
                        AudioJobStatusChoices.FAILED,
                        AudioJobStatusChoices.STALE,
                    ],
                    then=Value(FileAudioExtractionStateChoices.AUDIO_EXTRACTION_FAILED),
                ),
                default=Value(FileAudioExtractionStateChoices.PENDING_AUDIO_EXTRACTION),
                output_field=models.CharField(),
            )
        )


class File(BaseModel):
    """File uploaded by a user."""

    title = models.CharField(_("title"), max_length=255)
    creator = models.ForeignKey(
        User,
        on_delete=models.RESTRICT,
        related_name="files_created",
        blank=True,
        null=True,
    )
    deleted_at = models.DateTimeField(null=True, blank=True)
    hard_deleted_at = models.DateTimeField(null=True, blank=True)

    filename = models.CharField(max_length=255, null=False, blank=False)
    duration_seconds = models.FloatField()

    upload_state = models.CharField(
        max_length=25,
        choices=FileUploadStateChoices.choices,
    )
    lifecycle_state = models.CharField(
        max_length=30,
        choices=FileLifecycleStateChoices.choices,
        default=FileLifecycleStateChoices.ACTIVE,
    )
    mimetype = models.CharField(max_length=255, null=True, blank=True)
    size = models.BigIntegerField(null=True, blank=True)
    language = models.CharField(
        max_length=2,
        choices=ISO_639_1_CHOICES,
        default="fr",
    )
    participant_count = models.PositiveIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1)]
    )
    description = models.TextField(null=True, blank=True)
    malware_detection_info = models.JSONField(
        null=True,
        blank=True,
        default=dict,
        help_text=_("Malware detection info when the analysis status is unsafe."),
    )
    source = models.CharField(
        max_length=25,
        choices=FileSourceChoices.choices,
        default=FileSourceChoices.UNKNOWN,
    )
    original_object = models.ForeignKey(
        "ObjectStorageObject",
        on_delete=models.PROTECT,
        related_name="+",
    )
    temporary_upload_object = models.ForeignKey(
        "ObjectStorageObject",
        on_delete=models.PROTECT,
        related_name="+",
    )
    original_file_data_delete_at = models.DateTimeField()
    original_file_data_delete_at_with_grace_period = models.DateTimeField()
    file_auto_hard_delete_at = models.DateTimeField()
    file_auto_hard_delete_at_with_grace_period = models.DateTimeField()
    trashbin_purge_at = models.DateTimeField(null=True, blank=True)
    trashbin_purge_at_with_grace_period = models.DateTimeField(null=True, blank=True)

    objects = FileQuerySet.as_manager()

    class Meta:
        db_table = "file"
        verbose_name = _("File")
        verbose_name_plural = _("Files")
        ordering = ("created_at",)
        indexes = [
            models.Index(fields=["creator", "-created_at"]),
            # To ease with the deletion queries
            models.Index(fields=["-created_at"]),
            models.Index(
                fields=["original_file_data_delete_at"],
                name="file_original_delete_at_idx",
            ),
            models.Index(
                fields=["original_file_data_delete_at_with_grace_period"],
                name="file_original_delete_grace_idx",
            ),
            models.Index(
                fields=["file_auto_hard_delete_at"],
                name="file_hard_delete_at_idx",
            ),
            models.Index(
                fields=["file_auto_hard_delete_at_with_grace_period"],
                name="file_hard_delete_grace_idx",
            ),
            models.Index(
                fields=["trashbin_purge_at"],
                name="file_trashbin_purge_at_idx",
            ),
            models.Index(
                fields=["trashbin_purge_at_with_grace_period"],
                name="file_trashbin_purge_grace_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(hard_deleted_at__isnull=True) | Q(deleted_at__isnull=False),
                name="file_hard_delete_requires_soft_delete",
            ),
            models.CheckConstraint(
                condition=(
                    Q(trashbin_purge_at__isnull=True)
                    & Q(trashbin_purge_at_with_grace_period__isnull=True)
                )
                | (
                    Q(trashbin_purge_at__isnull=False)
                    & Q(trashbin_purge_at_with_grace_period__isnull=False)
                ),
                name="file_trashbin_deadlines",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        original_file_data_delete_at__lte=(
                            F("original_file_data_delete_at_with_grace_period")
                        )
                    )
                ),
                name="file_original_deadline_order",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        file_auto_hard_delete_at__lte=F(
                            "file_auto_hard_delete_at_with_grace_period"
                        )
                    )
                ),
                name="file_hard_delete_deadline_order",
            ),
            models.CheckConstraint(
                condition=(
                    (
                        Q(trashbin_purge_at__isnull=True)
                        & Q(trashbin_purge_at_with_grace_period__isnull=True)
                    )
                    | Q(trashbin_purge_at__lte=F("trashbin_purge_at_with_grace_period"))
                ),
                name="file_trashbin_deadline_order",
            ),
        ]

    def __str__(self):
        return str(self.title)

    @transaction.atomic
    def save(self, *args, **kwargs):
        """Set the upload state to pending if it's the first save and it's a file."""

        is_new = self._state.adding
        if is_new:
            self.upload_state = FileUploadStateChoices.PENDING
            self.lifecycle_state = FileLifecycleStateChoices.ACTIVE
            # The snapshot fields are required at the database level. Populate
            # provisional values before the insert; they are recalculated below
            # once auto_now_add has assigned created_at.
            self._set_configuration_snapshot(timezone.now())
            from core.object_storage import allocate_file_objects  # noqa: PLC0415

            allocate_file_objects(self)

        super().save(*args, **kwargs)
        if is_new:
            self._set_configuration_snapshot()
            super().save(
                update_fields=[
                    "original_file_data_delete_at",
                    "original_file_data_delete_at_with_grace_period",
                    "file_auto_hard_delete_at",
                    "file_auto_hard_delete_at_with_grace_period",
                ]
            )

    def clean(self):
        super().clean()
        validate_storage_reference(
            self.pk,
            "original_object",
            self.original_object,
            ObjectStorageObject.Kind.ORIGINAL,
        )
        validate_storage_reference(
            self.pk,
            "temporary_upload_object",
            self.temporary_upload_object,
            ObjectStorageObject.Kind.TEMPORARY,
        )

    def _set_configuration_snapshot(self, reference_time=None):
        """Persist the configuration selected by the creator's email domain."""
        profile = get_profile_for_email(self.creator.email if self.creator_id else None)
        reference_time = reference_time or self.created_at
        for field, value in profile.as_file_snapshot(reference_time).items():
            setattr(self, field, value)

    @property
    def configuration(self):
        """Return this file's persisted retention policy."""
        return get_profile_for_file(self)

    def delete(self, using=None, keep_parents=False):
        if self.deleted_at is None:
            raise RuntimeError("The file must be soft deleted before being deleted.")

        return super().delete(using, keep_parents)

    @property
    def is_ready(self):
        """Return whether the file is in a ready state"""
        return self.upload_state == FileUploadStateChoices.READY

    @property
    def extension(self):
        """Return the extension related to the filename."""
        if self.filename is None:
            raise RuntimeError(
                "The file must have a filename to compute its extension."
            )

        _, extension = splitext(self.filename)

        if extension:
            return extension.lstrip(".")

        return None

    @property
    def latest_audio_job(self):
        """Return the current attempt, including its transcoding source."""
        return (
            self.audio_jobs.select_related("output_object", "source_job__output_object")
            .order_by("-created_at", "-id")
            .first()
        )

    @property
    def audio_extraction_state(self):
        """Expose the existing API state from the latest attempt."""
        if hasattr(self, "inferred_audio_state"):
            return self.inferred_audio_state
        job = self.latest_audio_job
        if job is None:
            return FileAudioExtractionStateChoices.PENDING_AUDIO_EXTRACTION
        if job.status == AudioJobStatusChoices.PROCESSING or (
            job.status == AudioJobStatusChoices.PENDING
            and job.mode == AudioJobModeChoices.VALIDATION
        ):
            return FileAudioExtractionStateChoices.EXTRACTING_AUDIO
        if (
            job.status == AudioJobStatusChoices.SUCCESS
            and job.mode == AudioJobModeChoices.VALIDATION
        ):
            return FileAudioExtractionStateChoices.EXTRACTION_DONE
        if job.status in {AudioJobStatusChoices.FAILED, AudioJobStatusChoices.STALE}:
            return FileAudioExtractionStateChoices.AUDIO_EXTRACTION_FAILED
        return FileAudioExtractionStateChoices.PENDING_AUDIO_EXTRACTION

    def get_audio_extraction_state_display(self):
        """Return the localized extraction state label for the admin."""
        return dict(FileAudioExtractionStateChoices.choices)[
            self.audio_extraction_state
        ]

    @property
    def audio_object(self):
        """Return the current attempt's audio object, if one has been allocated."""
        job = self.latest_audio_job
        if job is None:
            return None
        if job.mode == AudioJobModeChoices.TRANSCODING:
            return job.output_object
        return job.source_job.output_object if job.source_job_id else None

    def get_abilities(self, user, *, access_status=None):
        """
        Compute and return abilities for a given user on the file.
        """
        # Characteristics that are based only on specific access
        is_creator = user == self.creator
        retrieve = is_creator
        is_deleted = self.deleted_at is not None
        is_hard_deleted = self.hard_deleted_at is not None
        can_update = is_creator and not is_deleted and user.is_authenticated
        can_hard_delete = (
            is_creator and user.is_authenticated and not is_hard_deleted and is_deleted
        )
        can_destroy = is_creator and not is_deleted and user.is_authenticated
        can_restore = (
            is_creator and is_deleted and user.is_authenticated and not is_hard_deleted
        )

        return {
            "destroy": can_destroy,
            "hard_delete": can_hard_delete,
            "retrieve": retrieve,
            "media_auth": retrieve and not is_hard_deleted,
            "partial_update": can_update,
            "update": can_update,
            "upload_ended": can_update
            and (access_status if access_status is not None else user.access_status)
            == "allowed",
            "restore": can_restore,
        }

    @transaction.atomic
    def soft_delete(self):
        """
        Soft delete the file.
        We still keep the .delete() method untouched for programmatic purposes.
        """
        if self.deleted_at:
            raise RuntimeError("This file is already deleted.")

        self.deleted_at = timezone.now()
        profile = get_profile_for_email(self.creator.email if self.creator_id else None)
        for field, value in profile.as_trashbin_snapshot(self.deleted_at).items():
            setattr(self, field, value)
        self.save(
            update_fields=[
                "deleted_at",
                "trashbin_purge_at",
                "trashbin_purge_at_with_grace_period",
            ]
        )

    def _lock_deletion_state(self) -> None:
        """Reload the deletion state under a row lock held by the caller's transaction."""
        self.refresh_from_db(
            from_queryset=File.objects.select_for_update(no_key=True),
            fields=[
                "deleted_at",
                "hard_deleted_at",
                "trashbin_purge_at",
                "trashbin_purge_at_with_grace_period",
            ],
        )

    @transaction.atomic
    def hard_delete(self) -> None:
        """Mark a soft-deleted file for permanent deletion or reject its current state."""
        self._lock_deletion_state()
        if self.hard_deleted_at:
            raise ValidationError(
                {
                    "hard_deleted_at": ValidationError(
                        _("This file is already hard deleted."),
                        code="file_hard_delete_already_effective",
                    )
                }
            )

        if self.deleted_at is None:
            raise ValidationError(
                {
                    "hard_deleted_at": ValidationError(
                        _("To hard delete a file, it must first be soft deleted."),
                        code="file_hard_delete_should_soft_delete_first",
                    )
                }
            )

        self.hard_deleted_at = timezone.now()
        self.save(update_fields=["hard_deleted_at"])

    @transaction.atomic
    def restore(self) -> None:
        """Restore a file from the trash if it is still within its restore window."""
        self._lock_deletion_state()
        if self.deleted_at is None:
            raise ValidationError(
                {
                    "deleted_at": ValidationError(
                        _("This item is not deleted."),
                        code="item_restore_not_deleted",
                    )
                }
            )

        if self.hard_deleted_at or timezone.now() > get_trashbin_cutoff(self):
            raise ValidationError(
                {
                    "deleted_at": ValidationError(
                        _("This item was permanently deleted and cannot be restored."),
                        code="item_restore_hard_deleted",
                    )
                }
            )

        # Restore the current item
        self.deleted_at = None
        self.trashbin_purge_at = None
        self.trashbin_purge_at_with_grace_period = None

        self.save(
            update_fields=[
                "deleted_at",
                "trashbin_purge_at",
                "trashbin_purge_at_with_grace_period",
            ]
        )


class AudioJobModeChoices(models.TextChoices):
    """Stages of audio preparation."""

    TRANSCODING = "transcoding", _("Transcoding")
    VALIDATION = "validation", _("Validation")


class AudioJobStatusChoices(models.TextChoices):
    """Lifecycle of one attempt; retries always create another row."""

    PENDING = "pending", _("Pending")
    PROCESSING = "processing", _("Processing")
    SUCCESS = "success", _("Success")
    FAILED = "failed", _("Failed")
    STALE = "stale", _("Stale")


class ObjectStorageObject(BaseModel):
    """An application-owned object location, including durable cleanup state."""

    class Kind(models.TextChoices):
        """Artifacts with distinct application lifecycles."""

        TEMPORARY = "temporary", "Temporary upload"
        ORIGINAL = "original", "Original"
        AUDIO = "audio", "Audio"
        TRANSCRIPT = "transcript", "Transcript"
        SUMMARY = "summary", "Summary"

    class State(models.TextChoices):
        """Presence is established separately from allocating a location."""

        PENDING = "pending", "Pending"
        AVAILABLE = "available", "Available"
        MISSING = "missing", "Missing"
        DELETING = "deleting", "Deleting"
        DELETED = "deleted", "Deleted"

    # File deletion releases these rows after the file and its jobs are gone.
    file = models.ForeignKey(
        File,
        on_delete=models.DO_NOTHING,
        related_name="storage_objects",
    )
    file_identifier = models.UUIDField(db_index=True)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    storage_bucket_name = models.CharField(max_length=63)
    key = models.CharField(max_length=1024)
    state = models.CharField(
        max_length=12, choices=State.choices, default=State.PENDING
    )
    size = models.PositiveBigIntegerField(null=True, blank=True)
    etag = models.CharField(max_length=255, blank=True, default="")
    checksum_algorithm = models.CharField(max_length=32, blank=True, default="")
    checksum_value = models.CharField(max_length=255, blank=True, default="")
    checksum_type = models.CharField(max_length=16, blank=True, default="")
    checksum_source = models.CharField(max_length=16, blank=True, default="")
    metadata_checked_at = models.DateTimeField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "object_storage_object"
        constraints = [
            models.UniqueConstraint(
                fields=["storage_bucket_name", "key"],
                name="storage_object_location_unique",
            ),
        ]
        indexes = [
            models.Index(fields=["state", "updated_at"]),
            models.Index(
                fields=["id"],
                condition=Q(state="deleting"),
                name="storage_object_deleting_idx",
            ),
        ]

    def __str__(self):
        return f"{self.storage_bucket_name}/{self.key}"

    def clean(self):
        super().clean()
        if self.file_id and self.file_id != self.file_identifier:
            raise ValidationError({"file": "The owning file identity must match."})
        if bool(self.checksum_algorithm) != bool(self.checksum_value):
            raise ValidationError("Checksum algorithm and value must be set together.")


@receiver(post_delete, sender=File)
def release_file_storage_objects(instance, using, **kwargs):
    """Remove cleaned storage rows once their protected references are gone."""
    ObjectStorageObject.objects.using(using).filter(file_id=instance.pk).delete()


@receiver(pre_delete, sender=File)
def protect_file_with_storage_objects(instance, using, **kwargs):
    """Reject file deletion while any owned storage still needs cleanup."""
    if (
        not File.objects.using(using)
        .select_for_update(no_key=True)
        .filter(pk=instance.pk)
        .exists()
    ):
        return
    objects = list(
        ObjectStorageObject.objects.using(using)
        .filter(file_id=instance.pk)
        .select_for_update()
        .order_by("pk")
    )
    remaining = [
        obj for obj in objects if obj.state != ObjectStorageObject.State.DELETED
    ]
    if remaining:
        raise ProtectedError("File storage cleanup has not completed.", remaining)


class AudioJob(BaseModel):
    """One worker attempt, with a permanent identity and storage destination."""

    file = models.ForeignKey(File, on_delete=models.CASCADE, related_name="audio_jobs")
    extraction_id = models.UUIDField(default=uuid.uuid4, editable=False)
    mode = models.CharField(max_length=12, choices=AudioJobModeChoices.choices)
    status = models.CharField(
        max_length=12,
        choices=AudioJobStatusChoices.choices,
        default=AudioJobStatusChoices.PENDING,
    )
    attempt_number = models.PositiveIntegerField(default=0)
    retry_of = models.OneToOneField(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="retry"
    )
    source_job = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="validations",
    )
    output_object = models.ForeignKey(
        ObjectStorageObject,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
    )
    started_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    duration_seconds = models.FloatField(null=True, blank=True)
    error = models.TextField(blank=True, default="")
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = "audio_job"
        ordering = ("created_at", "id")
        indexes = [
            models.Index(fields=["file", "-created_at", "-id"]),
            models.Index(fields=["mode", "status", "created_at"]),
            models.Index(fields=["status", "expires_at"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["extraction_id", "mode", "attempt_number"],
                name="audio_job_unique_attempt",
            ),
            models.CheckConstraint(
                condition=(
                    Q(mode="transcoding", output_object__isnull=False)
                    | Q(mode="validation", output_object__isnull=True)
                ),
                name="audio_job_output_matches_mode",
            ),
        ]

    def __str__(self):
        return f"{self.file_id} - {self.mode} - {self.status} - {self.id}"

    @transaction.atomic
    def save(self, *args, **kwargs):
        """Allocate an output object for each new transcoding attempt."""
        if (
            self._state.adding
            and self.mode == AudioJobModeChoices.TRANSCODING
            and not self.output_object_id
        ):
            from core.object_storage import create_object  # noqa: PLC0415

            self.output_object = create_object(
                self.file,
                ObjectStorageObject.Kind.AUDIO,
                f"{settings.FILE_UPLOAD_PATH}/{self.file_id}/audio/{self.id}.ogg",
            )
        super().save(*args, **kwargs)

    def clean(self):
        super().clean()
        validate_storage_reference(
            self.file_id,
            "output_object",
            self.output_object,
            ObjectStorageObject.Kind.AUDIO,
        )
        if self.mode == AudioJobModeChoices.VALIDATION and self.output_object_id:
            raise ValidationError(
                {"output_object": "Validation jobs do not produce objects."}
            )

    @property
    def file_creator(self) -> User | None:
        """Return the account associated with this attempt for admin auditing."""
        return self.file.creator


class TranscriptionUsage(BaseModel):
    """Audio charged to a user, retained independently of files and AI jobs."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="transcription_usages",
    )
    # A plain UUID preserves the charge when the source AI job is deleted.
    ai_job_id = models.UUIDField(unique=True)
    submitted_at = models.DateTimeField()
    duration_seconds = models.FloatField()
    ignored = models.BooleanField(default=False)
    ignored_reason = models.TextField(blank=True, default="")

    class Meta:
        db_table = "transcription_usage"
        indexes = [
            models.Index(
                fields=["user", "submitted_at"], name="transcript_usage_user_time_idx"
            ),
            models.Index(fields=["submitted_at"], name="transcript_usage_time_idx"),
        ]

    def __str__(self):
        return f"{self.user_id} - {self.duration_seconds}s - {self.ai_job_id}"


class AiJobStatusChoices(models.TextChoices):
    """Possible states of a file."""

    PENDING = "pending", _("Pending")
    SUCCESS = "success", _("Success")
    FAILED = "failed", _("Failed")


class AiJobTypeChoices(models.TextChoices):
    """Possible types of Ai Jobs."""

    TRANSCRIPT = "transcript", _("Transcript")
    SUMMARIZE = "summary", _("Summary")


class AiJobFailureReasonChoices(models.TextChoices):
    """Public reasons an AI job can fail."""

    AUDIO_TOO_LONG = "AUDIO_TOO_LONG", _("Audio too long")
    RATE_LIMIT_TRANSCRIPTION_EXCEEDED = (
        "RATE_LIMIT_TRANSCRIPTION_EXCEEDED",
        _("Transcription rate limit exceeded"),
    )
    UNKNOWN_FAILURE = "UNKNOWN_FAILURE", _("Unknown failure")


class TranscriptionPrompt(BaseModel):
    """Reusable prompt for the experimental direct transcription service."""

    name = models.CharField(max_length=255)
    text = models.TextField()
    is_default = models.BooleanField(
        default=False,
        help_text=_("Clear the current default before designating a new one."),
    )

    class Meta:
        ordering = ("name", "pk")
        constraints = [
            models.UniqueConstraint(
                fields=("is_default",),
                condition=Q(is_default=True),
                name="transcription_prompt_single_default",
                violation_error_message=_(
                    "A default transcription prompt already exists."
                ),
            ),
        ]

    def __str__(self) -> str:
        return self.name

    @classmethod
    def resolve(cls, user: User | None) -> str | None:
        """Return the user, exact email domain, or default prompt in that order."""
        if user is not None:
            targets = Q(user=user)
            if domain := get_email_domain(user.email):
                targets |= Q(domain=domain)
            prompt = (
                TranscriptionPromptAssignment.objects.filter(targets)
                .order_by(F("user_id").asc(nulls_last=True))
                .values_list("prompt__text", flat=True)
                .first()
            )
            if prompt is not None:
                return prompt
        return (
            cls.objects.filter(is_default=True).values_list("text", flat=True).first()
        )


class TranscriptionPromptAssignment(models.Model):
    """Associate one user or one normalized email domain with a prompt."""

    prompt = models.ForeignKey(
        TranscriptionPrompt, on_delete=models.CASCADE, related_name="assignments"
    )
    user = models.OneToOneField(User, on_delete=models.CASCADE, blank=True, null=True)
    domain = models.CharField(
        max_length=253,
        unique=True,
        blank=True,
        null=True,
        help_text=_("Enter an exact email domain, such as example.org."),
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(user__isnull=False, domain__isnull=True)
                    | (Q(user__isnull=True, domain__isnull=False) & ~Q(domain=""))
                ),
                name="transcription_prompt_assignment_one_target",
            ),
        ]

    def __str__(self) -> str:
        return str(self.user) if self.user_id else self.domain or ""

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Normalize individual writes and let the database arbitrate uniqueness."""
        self.clean()
        super().save(*args, **kwargs)

    def clean(self) -> None:
        """Normalize like identity email lookups and require exactly one target."""
        super().clean()
        self.domain = normalize_email_domain(self.domain or "") or None
        if (self.user_id is None) == (self.domain is None):
            raise ValidationError(_("Choose either a user or an email domain."))
        if self.domain is not None:
            try:
                DomainNameValidator()(self.domain)
            except ValidationError as error:
                raise ValidationError({"domain": error}) from error


class TranscriptionRoute(models.TextChoices):
    """Persist the routing decision before handing a transcript to a worker."""

    STANDARD = "standard", _("Standard")
    DIRECT = "direct", _("Direct")
    FALLBACK = "fallback", _("Fallback")


class AiFileJob(BaseModel):
    """
    A job that is run to process an audio file.
    """

    remote_job_id = models.CharField(max_length=255, unique=True, null=True, blank=True)
    transcription_route = models.CharField(
        max_length=8, choices=TranscriptionRoute.choices, blank=True, default=""
    )
    transcription_model = models.CharField(max_length=255, blank=True, default="")
    type = models.CharField(
        max_length=25,
        choices=AiJobTypeChoices.choices,
    )
    file = models.ForeignKey(File, on_delete=models.CASCADE, related_name="ai_jobs")
    result_object = models.ForeignKey(
        ObjectStorageObject,
        on_delete=models.PROTECT,
        related_name="+",
    )
    status = models.CharField(
        max_length=25,
        choices=AiJobStatusChoices.choices,
    )
    failure_reason = models.CharField(
        max_length=40,
        choices=AiJobFailureReasonChoices.choices,
        blank=True,
        default="",
    )
    language = models.CharField(
        max_length=2,
        choices=ISO_639_1_CHOICES,
        default="fr",
    )
    # Snapshot the hint used for this job, including for automatic retries.
    participant_count = models.PositiveIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1)]
    )
    docs_app_id = models.CharField(max_length=255, null=True, blank=True)
    docs_creation_in_progress = models.BooleanField(default=False)
    validated_audio_job = models.ForeignKey(
        AudioJob,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="transcriptions",
    )

    class Meta:
        db_table = "ai_job"
        verbose_name = _("AiJob")
        verbose_name_plural = _("AiJobs")
        ordering = ("created_at",)
        indexes = [
            models.Index(fields=["file", "type", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.file.title} - {self.type} - {self.status} - {self.id}"

    @transaction.atomic
    def save(self, *args, **kwargs):
        """Reserve the result object before submitting a new AI job."""
        if self._state.adding and not self.result_object_id:
            from core.object_storage import create_object  # noqa: PLC0415

            prefix, extension = (
                ("transcripts", "json")
                if self.type == AiJobTypeChoices.TRANSCRIPT
                else ("summaries", "txt")
            )
            self.result_object = create_object(
                self.file,
                self.type,
                f"{prefix}/{self.id}.{extension}",
            )
        super().save(*args, **kwargs)

    def clean(self):
        super().clean()
        validate_storage_reference(
            self.file_id,
            "result_object",
            self.result_object,
            self.type,
        )

    @transaction.atomic
    def mark_failed(
        self, reason=AiJobFailureReasonChoices.UNKNOWN_FAILURE, *, cleanup_now=True
    ):
        """Fail a pending job, queue its result deletion, and release its quota."""
        from core.object_storage import queue_object_deletion  # noqa: PLC0415

        reason = AiJobFailureReasonChoices(reason)
        job = (
            AiFileJob.objects.select_for_update()
            .filter(pk=self.pk, status=AiJobStatusChoices.PENDING)
            .first()
        )
        if job is None:
            return False
        self.status = AiJobStatusChoices.FAILED
        self.failure_reason = reason
        self.save(update_fields=["status", "failure_reason", "updated_at"])
        if self.type == AiJobTypeChoices.TRANSCRIPT:
            TranscriptionUsage.objects.filter(ai_job_id=self.pk, ignored=False).update(
                ignored=True,
                ignored_reason=f"Transcription failed: {self.failure_reason}",
                updated_at=timezone.now(),
            )
        queue_object_deletion(job.result_object, cleanup_now=cleanup_now)
        return True

    @transaction.atomic
    def delete(self, using=None, keep_parents=False):
        """Delete the AI job and its result file from object storage."""
        AiFileJob.objects.select_for_update().filter(pk=self.pk).exists()
        logger.info(
            "Deleted AI job %s and its result file if it exists %s",
            self.id,
            self.result_object.key,
        )
        from core.object_storage import (  # noqa: PLC0415
            delete_object,
        )
        from core.storage_migration import CLEANUP_SOURCE  # noqa: PLC0415

        obj = self.result_object
        now = timezone.now()
        ObjectStorageObject.objects.filter(pk=obj.pk).update(
            state=ObjectStorageObject.State.DELETING, updated_at=now
        )
        # The authoritative row lock serializes cutover before we find its copies.
        copies = ObjectStorageObject.objects.filter(
            file_id=obj.file_id,
            checksum_source=CLEANUP_SOURCE,
            etag=str(obj.pk),
        )
        copies.exclude(state=ObjectStorageObject.State.DELETED).update(
            state=ObjectStorageObject.State.DELETING,
            metadata_checked_at=now,
            updated_at=now,
        )
        result = super().delete(using=using, keep_parents=keep_parents)

        def delete_result_objects():
            delete_object(obj)
            for copy in copies.filter(state=ObjectStorageObject.State.DELETING):
                delete_object(copy)

        transaction.on_commit(delete_result_objects)
        return result

    def to_markdown(self, language: str = "en") -> str:
        """Return the AI job result as a markdown string."""
        if self.status != AiJobStatusChoices.SUCCESS:
            raise ValueError(f"Job status is not success: {self.status}")

        content = read_stored_result(
            get_storage_for_object(self.result_object),
            self.result_object.key,
            self.type,
        )

        if self.type == AiJobTypeChoices.TRANSCRIPT:
            whisper_response = WhisperXResponse.model_validate_json(content)
            return format_transcript_for_markdown(whisper_response, language)
        if self.type == AiJobTypeChoices.SUMMARIZE:
            # Should translate this
            return "# Résumé \n \n " + content.decode("utf-8")

        raise NotImplementedError(f"Unknown job type: {self.type}")
