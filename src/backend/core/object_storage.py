"""Register storage locations and observe metadata without downloading content."""

# Model save hooks import this service lazily after model loading.
# pylint: disable=cyclic-import

import base64
import hashlib
from logging import getLogger
from os.path import splitext
from time import perf_counter_ns

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.utils import timezone

from botocore.exceptions import BotoCoreError, ClientError
from lasuite.future.logging import audit
from storages.backends.s3 import S3Storage

from core.auditing import user_audit_actor
from core.configuration import get_profile_for_email
from core.models import File, FileUploadStateChoices, ObjectStorageObject
from core.storage import get_storage_for_object

CHECKSUM_FIELDS = (
    ("ChecksumSHA256", "SHA256"),
    ("ChecksumSHA1", "SHA1"),
    ("ChecksumCRC64NVME", "CRC64NVME"),
    ("ChecksumCRC32C", "CRC32C"),
    ("ChecksumCRC32", "CRC32"),
)
ABSENT_CODES = {"404", "NoSuchKey", "NotFound"}
logger = getLogger(__name__)


class ObjectIntegrityError(ValueError):
    """A metadata observation conflicts with a published integrity baseline."""


def create_object(file, kind, key, *, bucket=None):
    """Allocate one location; existing artifacts always use their own references."""
    is_new = file._state.adding  # noqa: SLF001 pylint: disable=protected-access
    obj = ObjectStorageObject(
        file_id=file.pk,
        file_identifier=file.pk,
        kind=kind,
        storage_bucket_name=bucket or file.original_object.storage_bucket_name,
        key=key,
    )
    if is_new:
        # Both rows are inserted in File.save's transaction. The deferred foreign
        # key is checked at commit, after the file can reference its objects.
        obj.full_clean(exclude={"file"})
        obj.save_base(force_insert=True)
    else:
        obj.save(force_insert=True)
    return obj


def allocate_file_objects(file):
    """Allocate both upload locations before inserting a new owning file."""
    profile = get_profile_for_email(file.creator.email if file.creator_id else None)
    extension = splitext(file.filename)[1]
    for field, kind, prefix in (
        (
            "original_object",
            ObjectStorageObject.Kind.ORIGINAL,
            settings.FILE_UPLOAD_PATH,
        ),
        (
            "temporary_upload_object",
            ObjectStorageObject.Kind.TEMPORARY,
            settings.FILE_UPLOAD_TMP_PATH,
        ),
    ):
        if not getattr(file, f"{field}_id"):
            setattr(
                file,
                field,
                create_object(
                    file,
                    kind,
                    f"{prefix}/{file.pk}{extension}",
                    bucket=profile.storage_bucket_name,
                ),
            )


def head_object(obj):
    """Read provider checksums if supported; never treat permission errors as absence."""
    storage = get_storage_for_object(obj)
    if not isinstance(storage, S3Storage):
        if not storage.exists(obj.key):
            return None
        return {"ContentLength": storage.size(obj.key)}
    return head_s3_object(storage.connection.meta.client, obj)


def head_s3_object(client, obj):
    """Read S3 metadata, requesting provider checksums when supported."""
    params = {"Bucket": obj.storage_bucket_name, "Key": obj.key}
    try:
        try:
            return client.head_object(**params, ChecksumMode="ENABLED")
        except ClientError as exc:
            error = exc.response.get("Error", {})
            code = error.get("Code")
            message = error.get("Message", "").lower()
            # Some S3-compatible providers do not implement checksum retrieval.
            # Do not downgrade authorization, KMS, or transient failures.
            unsupported = code in {"NotImplemented", "UnsupportedOperation", "501"}
            unsupported |= code in {"InvalidArgument", "InvalidRequest"} and (
                "checksum" in message
            )
            if not unsupported:
                raise
            return client.head_object(**params)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in ABSENT_CODES:
            return None
        raise


def metadata_values(head):
    """Keep checksum semantics separate from the opaque ETag."""
    values = {
        "size": head["ContentLength"],
        "etag": head.get("ETag", ""),
        "metadata_checked_at": timezone.now(),
    }
    for field, algorithm in CHECKSUM_FIELDS:
        if head.get(field):
            values.update(
                checksum_algorithm=algorithm,
                checksum_value=head[field],
                checksum_type=head.get("ChecksumType", "UNKNOWN"),
                checksum_source="provider",
            )
            break
    return values


def check_integrity(obj, head):
    """Compare only metadata with matching, full-object checksum semantics."""
    if head is None or obj.published_at is None:
        return
    if obj.size is not None and obj.size != head["ContentLength"]:
        raise ObjectIntegrityError("Published storage object size changed")
    values = metadata_values(head)
    if (
        obj.checksum_type == "FULL_OBJECT"
        and values.get("checksum_type") == "FULL_OBJECT"
        and obj.checksum_algorithm == values.get("checksum_algorithm")
        and obj.checksum_value != values.get("checksum_value")
    ):
        raise ObjectIntegrityError("Published storage object checksum changed")


def observe_object(obj, *, publish=False):
    """Record a HEAD observation only if no writer changed the row meanwhile."""
    before = obj.updated_at
    head = head_object(obj)
    check_integrity(obj, head)
    now = timezone.now()
    values = {"metadata_checked_at": now, "updated_at": now}
    if head is None:
        values["state"] = ObjectStorageObject.State.MISSING
    else:
        values.update(metadata_values(head))
        if publish or obj.state == ObjectStorageObject.State.AVAILABLE:
            values["state"] = ObjectStorageObject.State.AVAILABLE
            values["published_at"] = obj.published_at or now
        else:
            values["state"] = ObjectStorageObject.State.PENDING
    # A fresh checksum-less observation must not clear an existing checksum.
    # Keep the original integrity baseline, including its algorithm and provenance.
    if obj.checksum_value:
        for field in (
            "checksum_algorithm",
            "checksum_value",
            "checksum_type",
            "checksum_source",
        ):
            values.pop(field, None)
    updated = (
        ObjectStorageObject.objects.filter(
            pk=obj.pk,
            updated_at=before,
        )
        .exclude(
            state__in=[
                ObjectStorageObject.State.DELETING,
                ObjectStorageObject.State.DELETED,
            ]
        )
        .update(**values)
    )
    obj.refresh_from_db()
    return bool(updated)


def publish_object(obj, *, content=None, head=None):
    """Publish a completed write; metadata observation is not a content recheck."""
    now = timezone.now()
    values = {
        "state": ObjectStorageObject.State.AVAILABLE,
        "published_at": obj.published_at or now,
        "updated_at": now,
        "deleted_at": None,
    }
    if head is not None:
        values.update(metadata_values(head))
    if content is not None:
        values.update(
            size=len(content),
            checksum_algorithm="SHA256",
            checksum_value=base64.b64encode(hashlib.sha256(content).digest()).decode(
                "ascii"
            ),
            checksum_type="FULL_OBJECT",
            checksum_source="application",
        )
    ObjectStorageObject.objects.filter(pk=obj.pk).exclude(
        state__in=[
            ObjectStorageObject.State.DELETING,
            ObjectStorageObject.State.DELETED,
        ]
    ).update(**values)
    obj.refresh_from_db()


@transaction.atomic
def store_result(obj, content, content_type):
    """Serialize bounded AI result writes and reject changes to published bytes."""
    obj = ObjectStorageObject.objects.select_for_update().get(pk=obj.pk)
    storage = get_storage_for_object(obj)
    digest = base64.b64encode(hashlib.sha256(content).digest()).decode("ascii")
    if obj.state in {obj.State.DELETING, obj.State.DELETED}:
        raise ValueError("Cannot write a deleted storage object")
    if obj.published_at is not None:
        if (
            obj.checksum_algorithm != "SHA256"
            or obj.checksum_type != "FULL_OBJECT"
            or obj.checksum_value != digest
        ):
            raise ValueError("Cannot overwrite a published storage object")
        if obj.state == obj.State.AVAILABLE:
            return
    storage.connection.meta.client.put_object(
        Bucket=obj.storage_bucket_name,
        Key=obj.key,
        Body=content,
        ContentType=content_type,
    )
    publish_object(obj, content=content)


def delete_object(obj, *, respect_retention=False, audit_context=None):
    """Delete a tracked storage object and attribute its outcome to an optional run."""
    started_at = perf_counter_ns()
    from core.storage_migration import (  # noqa: PLC0415 # pylint: disable=import-outside-toplevel
        CLEANUP_SOURCE,
        cleanup_due,
    )

    # Explicit deletion intent must survive a storage failure. Resolve the current
    # location only after locking; a migration may have moved it while we waited.
    if not respect_retention:
        ObjectStorageObject.objects.filter(pk=obj.pk).update(
            state=ObjectStorageObject.State.DELETING, updated_at=timezone.now()
        )
    with transaction.atomic():
        # Load the owner for the audit callback while the file still exists. Keep
        # the lock on the object alone to preserve the file-before-object lock order.
        obj = (
            ObjectStorageObject.objects.select_related("file__creator")
            .select_for_update(of=("self",))
            .filter(pk=obj.pk)
            .first()
        )
        if obj is None:
            return False
        if respect_retention and (
            obj.state != obj.State.DELETING or not cleanup_due(obj)
        ):
            return False
        object_id = str(obj.pk)
        try:
            try:
                get_storage_for_object(obj).delete(obj.key)
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") not in ABSENT_CODES:
                    raise
        except (BotoCoreError, ClientError, ImproperlyConfigured, OSError) as exc:
            _audit_object_deletion(
                obj,
                object_id,
                audit_context=audit_context,
                error_type=type(exc).__name__,
                duration=perf_counter_ns() - started_at,
            )
            raise
        if obj.checksum_source == CLEANUP_SOURCE:
            obj.delete()
        else:
            now = timezone.now()
            ObjectStorageObject.objects.filter(pk=obj.pk).update(
                state=ObjectStorageObject.State.DELETED, deleted_at=now, updated_at=now
            )
        transaction.on_commit(
            lambda: _audit_object_deletion(
                obj,
                object_id,
                audit_context=audit_context,
                duration=perf_counter_ns() - started_at,
            ),
            robust=True,
        )
    return True


def _audit_object_deletion(
    obj: ObjectStorageObject,
    object_id: str,
    *,
    audit_context: dict[str, object] | None,
    error_type: str | None = None,
    duration: int | None = None,
) -> None:
    """Record the deletion outcome for the location resolved under the row lock."""
    audit.log(
        "storage.object.delete",
        request=audit.RequestContext(),
        target={"id": str(obj.file_identifier), "sub_type": "file"},
        user_target=obj.file.creator,
        object_id=object_id,
        object_kind=obj.kind,
        object_path=str(obj),
        outcome=audit.Outcome.FAILURE if error_type else audit.Outcome.SUCCESS,
        error_type=error_type,
        duration=duration,
        **(audit_context or {}),
    )


@transaction.atomic
def queue_object_deletion(obj, *, cleanup_now=True):
    """Persist deletion intent for a job artifact and its migration copies."""
    # pylint: disable-next=import-outside-toplevel
    from core.storage_migration import CLEANUP_SOURCE  # noqa: PLC0415

    now = timezone.now()
    # Lock the authoritative row before finding copies created by a cutover.
    ObjectStorageObject.objects.filter(pk=obj.pk).exclude(
        state=obj.State.DELETED
    ).update(state=obj.State.DELETING, updated_at=now)
    copies = ObjectStorageObject.objects.filter(
        file_id=obj.file_id, checksum_source=CLEANUP_SOURCE, etag=str(obj.pk)
    ).exclude(state=obj.State.DELETED)
    copies.update(state=obj.State.DELETING, metadata_checked_at=now, updated_at=now)

    def cleanup():
        for location in (obj, *copies):
            try:
                delete_object(location, respect_retention=True)
            except (BotoCoreError, ClientError, ImproperlyConfigured, OSError) as exc:
                logger.warning(
                    "Storage deletion for %s failed: %s",
                    location.pk,
                    type(exc).__name__,
                )

    if cleanup_now:
        transaction.on_commit(cleanup)


@transaction.atomic
def delete_expired_upload(obj, cutoff, *, audit_context=None):
    """Delete a temporary upload after serializing with upload finalization."""
    file = File.objects.select_for_update(no_key=True).filter(pk=obj.file_id).first()
    if file is None:
        return False
    attached = file.temporary_upload_object_id == obj.pk
    if attached and file.upload_state == FileUploadStateChoices.ANALYZING:
        return False
    obj = (
        file.storage_objects.select_for_update()
        .filter(
            pk=obj.pk, kind=ObjectStorageObject.Kind.TEMPORARY, created_at__lt=cutoff
        )
        .exclude(state=ObjectStorageObject.State.DELETED)
        .first()
    )
    if obj is None:
        return False
    return delete_object(obj, audit_context=audit_context)


@transaction.atomic
def finalize_file_deletion(file_id, *, audit_context=None):
    """Remove a hard-deleted file and audit its purge after storage cleanup."""
    started_at = perf_counter_ns()
    file = (
        File.objects.select_for_update(no_key=True)
        .filter(pk=file_id, hard_deleted_at__isnull=False)
        .first()
    )
    if (
        file
        and not file.storage_objects.exclude(
            state=ObjectStorageObject.State.DELETED
        ).exists()
    ):
        target = {"id": str(file.pk), "sub_type": "file"}
        user_target = user_audit_actor(file.creator)
        file.delete()
        transaction.on_commit(
            lambda: audit.log(
                "file.purge",
                request=audit.RequestContext(),
                target=target,
                user_target=user_target,
                duration=perf_counter_ns() - started_at,
                **(audit_context or {}),
            ),
            robust=True,
        )


@transaction.atomic
def delete_file_objects(file, *, original_only=False, audit_context=None):
    """Commit cleanup intent for current and historical locations before deletion."""
    objects = ObjectStorageObject.objects.filter(file_id=file.pk).exclude(
        state=ObjectStorageObject.State.DELETED
    )
    if original_only:
        objects = objects.filter(
            kind__in=[
                ObjectStorageObject.Kind.ORIGINAL,
                ObjectStorageObject.Kind.TEMPORARY,
                ObjectStorageObject.Kind.AUDIO,
            ]
        )
    # Lock authoritative rows first, then requery migration cleanup obligations:
    # a transfer can create a source obligation while we wait on its object lock.
    for locations in (
        objects.exclude(checksum_source="migration"),
        objects.filter(checksum_source="migration"),
    ):
        locations.update(
            state=ObjectStorageObject.State.DELETING, updated_at=timezone.now()
        )

    def delete_objects():
        for locations in (
            objects.exclude(checksum_source="migration"),
            objects.filter(checksum_source="migration"),
        ):
            for obj in locations.order_by("pk").iterator():
                delete_object(obj, audit_context=audit_context)
        if not original_only:
            finalize_file_deletion(file.pk, audit_context=audit_context)

    transaction.on_commit(delete_objects)
