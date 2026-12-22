"""API endpoints"""
# pylint: disable=too-many-lines

import re
from dataclasses import replace
from functools import partial
from logging import getLogger
from urllib.parse import unquote, urljoin, urlparse

from django.conf import settings
from django.db import transaction
from django.db.models import Prefetch
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from botocore.exceptions import ClientError
from django_filters import rest_framework as django_filters
from lasuite.future.logging import audit
from pydantic import ValidationError
from rest_framework import (
    decorators,
    filters,
    mixins,
    pagination,
    viewsets,
)
from rest_framework import (
    exceptions as drf_exceptions,
)
from rest_framework import (
    response as drf_response,
)
from rest_framework import (
    status as drf_status,
)
from rest_framework_simplejwt.authentication import JWTAuthentication

from core import analytics, models, utils, webhook_models
from core.api.filters import ListFileFilter
from core.api.parsers import BoundedWebhookJSONParser, BoundedWebhookMultiPartParser
from core.audio_jobs import start_audio_extraction
from core.auditing import FileAuditMixin, file_target
from core.authentication.webhooks import AiWebhookAuthentication
from core.configuration import (
    filter_files_by_policy_cutoff,
    get_bucket_configurations,
    get_profile_for_email,
)
from core.object_storage import observe_object
from core.payloads import PayloadLimitExceeded, read_stored_result
from core.storage import get_storage_bucket_name, get_storage_for_object
from core.storage_migration import retained_copy
from core.tasks.file import (
    DocumentCreationAlreadyInProgress,
    TranscriptionAlreadyPending,
    call_transcribe_service,
    create_document_in_docs,
    create_transcription_job,
    handle_transcript_received,
    process_file_deletion,
    store_summary,
)
from core.tasks.retry import DefinitiveHTTPError, RetryableHTTPError

from ..models import (
    AiFileJob,
    AiJobStatusChoices,
    AiJobTypeChoices,
    FileSourceChoices,
)
from . import permissions, serializers, throttling

# pylint: disable=too-many-ancestors

logger = getLogger(__name__)

FILE_FOLDER = settings.FILE_UPLOAD_PATH
UUID_REGEX = (
    r"[a-fA-F0-9]{8}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{12}"
)
FILE_EXT_REGEX = r"[\d\w]+"
BUCKET_REGEX = r"[a-z0-9](?:[a-z0-9.-]{1,61}[a-z0-9])?"
MEDIA_STORAGE_URL_PATTERN = re.compile(
    f"{settings.MEDIA_URL:s}"
    rf"(?:(?P<bucket>{BUCKET_REGEX:s})/)?"
    rf"(?P<key>{FILE_FOLDER:s}/(?P<pk>{UUID_REGEX:s})"
    rf"(?:\.{FILE_EXT_REGEX:s}|\.audio\.ogg|/audio/{UUID_REGEX:s}\.ogg))$"
)


class NestedGenericViewSet(viewsets.GenericViewSet):
    """
    A generic Viewset aims to be used in a nested route context.
    e.g: `/api/v1.0/resource_1/<resource_1_pk>/resource_2/<resource_2_pk>/`

    It allows to define all url kwargs and lookup fields to perform the lookup.
    """

    lookup_fields: list[str] = ["pk"]
    lookup_url_kwargs: list[str] = []

    def __getattribute__(self, file):
        """
        This method is overridden to allow to get the last lookup field or lookup url kwarg
        when accessing the `lookup_field` or `lookup_url_kwarg` attribute. This is useful
        to keep compatibility with all methods used by the parent class `GenericViewSet`.
        """
        if file in ["lookup_field", "lookup_url_kwarg"]:
            return getattr(self, file + "s", [None])[-1]

        return super().__getattribute__(file)

    def get_queryset(self):
        """
        Get the list of files for this view.

        `lookup_fields` attribute is enumerated here to perform the nested lookup.
        """
        queryset = super().get_queryset()

        # The last lookup field is removed to perform the nested lookup as it corresponds
        # to the object pk, it is used within get_object method.
        lookup_url_kwargs = (
            self.lookup_url_kwargs[:-1]
            if self.lookup_url_kwargs
            else self.lookup_fields[:-1]
        )

        filter_kwargs = {}
        for index, lookup_url_kwarg in enumerate(lookup_url_kwargs):
            if lookup_url_kwarg not in self.kwargs:
                raise KeyError(
                    f"Expected view {self.__class__.__name__} to be called with a URL "
                    f'keyword argument named "{lookup_url_kwarg}". Fix your URL conf, or '
                    "set the `.lookup_fields` attribute on the view correctly."
                )

            filter_kwargs.update(
                {self.lookup_fields[index]: self.kwargs[lookup_url_kwarg]}
            )

        return queryset.filter(**filter_kwargs)


class SerializerPerActionMixin:
    """
    A mixin to allow to define serializer classes for each action.

    This mixin is useful to avoid to define a serializer class for each action in the
    `get_serializer_class` method.
    """

    serializer_classes: dict[str, type] = {}
    default_serializer_class: type = None

    def get_serializer_class(self):
        """
        Return the serializer class to use depending on the action.
        """
        return self.serializer_classes.get(self.action, self.default_serializer_class)


class Pagination(pagination.PageNumberPagination):
    """Pagination to display no more than 100 objects per page sorted by creation date."""

    ordering = "-created_at"
    max_page_size = 100
    page_size_query_param = "page_size"


class UserViewSet(
    mixins.UpdateModelMixin, viewsets.GenericViewSet, mixins.ListModelMixin
):
    """User ViewSet"""

    permission_classes = [permissions.IsSelf]
    queryset = models.User.objects.all()
    serializer_class = serializers.UserSerializer

    def get_queryset(self):
        """
        Limit listed users by querying the email field with a trigram similarity
        search if a query is provided.
        Limit listed users by excluding users already in the document if a document_id
        is provided.
        """
        queryset = self.queryset

        if self.action == "list":
            if not settings.ALLOW_UNSECURE_USER_LISTING:
                return models.User.objects.none()

            # Filter users by email similarity
            if query := self.request.GET.get("q", ""):
                queryset = queryset.filter(email__trigram_word_similar=query)

        return queryset

    @decorators.action(
        detail=False,
        methods=["get"],
        url_name="me",
        url_path="me",
        permission_classes=[permissions.IsAuthenticated],
    )
    def get_me(self, request):
        """
        Return information on currently logged user
        """
        context = {"request": request}
        return drf_response.Response(
            self.serializer_class(request.user, context=context).data
        )


# pylint: disable=too-many-public-methods
class FileViewSet(
    FileAuditMixin,
    SerializerPerActionMixin,
    mixins.CreateModelMixin,
    mixins.DestroyModelMixin,
    mixins.UpdateModelMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """
    FileViewSet API.

    This viewset provides CRUD operations and additional actions for managing files.

    ### API Endpoints:
    1. **List**: Retrieve a paginated list of files.
       Example: GET /files/?page=2
    2. **Retrieve**: Get a specific file by its ID.
       Example: GET /files/{id}/
    3. **Create**: Create a new file.
       Example: POST /files/
    4. **Update**: Update a file by its ID.
       Example: PUT /files/{id}/
    5. **Delete**: Soft delete a file by its ID.
       Example: DELETE /files/{id}/


    ### Ordering: created_at, updated_at, title

        Example:
        - Ascending: GET /api/v1.0/files/?ordering=created_at

    ### Filtering:
        - `is_creator_me=true`: Returns files created by the current user.
        - `is_creator_me=false`: Returns files created by other users.
        - `is_deleted=false`: Returns files that are not (soft) deleted

        Example:
        - GET /api/v1.0/files/?is_creator_me=true
        - GET /api/v1.0/files/?is_creator_me=false&is_deleted=false

    ### Notes:
    - Implements soft delete logic to retain file
    """

    audit_actions = {
        "create": "file.upload.authorize",
        "list": "file.list",
        "destroy": "file.soft_delete",
    }

    ordering = ["-created_at"]
    ordering_fields = ["created_at", "updated_at", "title"]
    pagination_class = Pagination
    permission_classes = [
        permissions.FilePermission,
        permissions.CanProcessFiles,
    ]
    queryset = models.File.objects.filter(hard_deleted_at__isnull=True)
    default_serializer_class = serializers.FileSerializer
    serializer_classes = {
        "retrieve": serializers.ListFileSerializer,
        "list": serializers.ListFileSerializer,
        "create": serializers.CreateFileSerializer,
    }
    filter_backends = (django_filters.DjangoFilterBackend, filters.OrderingFilter)
    filterset_class = ListFileFilter
    throttle_classes_by_action = {
        "create": (
            throttling.FileCreateThrottleBurst,
            throttling.FileCreateThrottleSustained,
        ),
        "upload_ended": (
            throttling.FileUploadEndedThrottleBurst,
            throttling.FileUploadEndedThrottleSustained,
        ),
    }

    def get_throttles(self):
        """Apply per-user limits to file creation and upload finalization."""
        throttle_classes = self.throttle_classes_by_action.get(self.action)
        if throttle_classes:
            # DRF throttles hold request state, so instances must not be shared.
            return [throttle_class() for throttle_class in throttle_classes]
        return super().get_throttles()

    def get_queryset(self):
        """Get queryset that defaults to the the current request user."""
        user = self.request.user
        queryset = (
            super()
            .get_queryset()
            .visible_in_api()
            .select_related("creator", "original_object", "temporary_upload_object")
            .with_audio_state()
            .prefetch_related(
                Prefetch("ai_jobs", queryset=AiFileJob.objects.order_by("-created_at"))
            )
        )
        if not user.is_authenticated:
            return queryset.none()

        # For now, we force the filtering on the current user in all cases, might evolve later
        queryset = queryset.filter(creator=user)
        return queryset

    def list(self, request, *args, **kwargs):
        """List files and periodically refresh the user's analytics properties."""
        response = super().list(request, *args, **kwargs)
        client_source = (
            "mobile"
            if isinstance(request.successful_authenticator, JWTAuthentication)
            else "web"
        )
        analytics.capture_files_listed(user=request.user, client_source=client_source)
        files = (
            response.data
            if isinstance(response.data, list)
            else response.data["results"]
        )
        self.audit_details = {
            "files": [
                {key: item[key] for key in ("id", "filename", "size", "mimetype")}
                for item in files
            ]
        }
        self.audit_user_target = request.user
        return response

    def get_response_for_queryset(self, queryset, context=None):
        """Return paginated response for the queryset if requested."""
        context = context or self.get_serializer_context()
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True, context=context)
            result = self.get_paginated_response(serializer.data)
            return result

        serializer = self.get_serializer(queryset, many=True, context=context)
        return drf_response.Response(serializer.data)

    @decorators.action(detail=False, methods=["get"], url_path="upload-limit")
    def upload_limit(self, request):
        """Report the retained audio uploads counted toward the per-user limit."""
        count = models.File.objects.count_for_upload_limit(request.user)
        limit = (
            settings.FILE_UPLOAD_MAX_COUNT_BY_USER
            if settings.FILE_UPLOAD_APPLY_RESTRICTIONS
            else None
        )
        return drf_response.Response({"count": count, "limit": limit})

    def perform_create(self, serializer):
        """Set the current user as creator of the newly created file."""

        if settings.FILE_UPLOAD_APPLY_RESTRICTIONS:
            count = models.File.objects.count_for_upload_limit(self.request.user)

            if count >= settings.FILE_UPLOAD_MAX_COUNT_BY_USER:
                logger.info(
                    "create_item: user reached max files per user",
                )
                raise drf_exceptions.PermissionDenied(
                    _("You have reached the maximum number of files for this type.")
                )

        self.audit_target = serializer.save(creator=self.request.user)

    def perform_update(self, serializer):
        """Audit a change to the file's displayed name."""
        old_title = serializer.instance.title
        file = serializer.save()
        if file.title != old_title:
            audit.log(
                "file.rename",
                request=self.request,
                target=file_target(file),
                user_target=file.creator,
                filename={"from": old_title, "to": file.title},
            )

    def perform_destroy(self, instance):
        """Override to implement a soft delete instead of dumping the record in database."""
        instance.soft_delete()
        analytics.capture_event(
            analytics.AnalyticsEvent.FILE_SOFT_DELETED,
            user=self.request.user,
            properties={
                "duration_seconds": instance.duration_seconds,
                "mimetype": instance.mimetype,
                "size": instance.size,
                "id": instance.id,
                "lifespan_seconds": (
                    instance.deleted_at - instance.created_at
                ).total_seconds(),
            },
        )

    @decorators.action(
        detail=True,
        methods=["post"],
        url_path="upload-ended",
        audit_action="file.upload.finalize",
    )
    # pylint: disable=too-many-branches,too-many-statements
    def upload_ended(self, request, *args, **kwargs):  # noqa: PLR0912, PLR0915
        """
        Check the actual uploaded file and mark it as ready.
        """
        # Ensures we go through authorization checks
        file = self.get_object()

        # Serialize slot reservations for this creator, including different files.
        # ANALYZING uploads count too, so the lock need not cover storage I/O.
        with transaction.atomic():
            utils.acquire_transaction_lock(f"upload-quota:{file.creator_id}")
            # Try to update the file with the new state. If the file is already in this state
            # we are in a concurrent request, and we should reject that request
            updated_rows = models.File.objects.filter(
                upload_state=models.FileUploadStateChoices.PENDING,
                pk=kwargs["pk"],
            ).update(upload_state=models.FileUploadStateChoices.ANALYZING)
            if updated_rows != 1:
                raise drf_exceptions.ValidationError(
                    {
                        "file": "This action is only available for files in PENDING state."
                    },
                    code="file_upload_state_not_pending",
                )
            if models.ObjectStorageObject.objects.filter(
                pk=file.temporary_upload_object_id,
                state=models.ObjectStorageObject.State.DELETED,
            ).exists():
                raise drf_exceptions.NotFound(
                    detail="The temporary upload does not exist. Please upload the file again.",
                    code="temporary_upload_not_found",
                )

            if settings.FILE_UPLOAD_APPLY_RESTRICTIONS:
                count = models.File.objects.count_for_upload_limit(file.creator)
                if count > settings.FILE_UPLOAD_MAX_COUNT_BY_USER:
                    # Roll back the reservation so the upload can be retried after deletion.
                    raise drf_exceptions.PermissionDenied(
                        _("You have reached the maximum number of files for this type.")
                    )
        file.refresh_from_db()

        storage = get_storage_for_object(file.original_object)
        bucket_name = get_storage_bucket_name(storage)
        s3_client = storage.connection.meta.client
        validation_error = None

        try:
            # We copy the file to its final destination, we will run the checks on that
            # final file and ignore any updates to the temporary file. (We cannot revoke the policy,
            # so the temporary file might still be updated after that.)
            # The temporary folders will need to be cleaned periodically
            try:
                s3_client.copy_object(
                    Bucket=bucket_name,
                    Key=file.original_object.key,
                    CopySource={
                        "Bucket": file.temporary_upload_object.storage_bucket_name,
                        "Key": file.temporary_upload_object.key,
                    },
                )
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") == "NoSuchKey":
                    # Mobile clients restart the upload on a finalization 404,
                    # instead of repeatedly finalizing an object that is gone.
                    raise drf_exceptions.NotFound(
                        detail="The temporary upload does not exist. Please upload the file again.",
                        code="temporary_upload_not_found",
                    ) from e
                raise

            head_response = s3_client.head_object(
                Bucket=bucket_name, Key=file.original_object.key
            )
            file_size = head_response["ContentLength"]
            # python-magic recommends using at least the first 2048 bytes
            # to reduce incorrect identification.
            # This is a tradeoff between pulling in the whole file and
            # the most likely relevant bytes
            # of the file for mime type identification.
            if file_size > 2048:
                range_response = s3_client.get_object(
                    Bucket=bucket_name,
                    Key=file.original_object.key,
                    Range="bytes=0-2047",
                )
                file_head = range_response["Body"].read()
            else:
                file_head = s3_client.get_object(
                    Bucket=bucket_name, Key=file.original_object.key
                )["Body"].read()

            logger.info(
                "upload_ended: detecting mimetype for file: %s",
                file.original_object.key,
            )
            mimetype = utils.detect_mimetype(file_head, filename=file.filename)

            if (
                mimetype == "video/mp4"
                and head_response["ContentType"]
                in {
                    "audio/mp4",
                    "audio/x-m4a",
                }
            ) or (
                mimetype == "video/webm"
                and "audio/webm" in head_response["ContentType"]
            ):
                logger.info(
                    "upload_ended: detected mimetype for file %s is %s "
                    "but it was declared as %s, leaving it that way.",
                    file.original_object.key,
                    mimetype,
                    head_response["ContentType"],
                )
                mimetype = head_response["ContentType"]

            self.audit_target = file_target(file)
            self.audit_user_target = file.creator
            self.audit_target["raw"].update(size=file_size, mimetype=mimetype)
            audit.log(
                "file.upload.inspect",
                request=request,
                target=self.audit_target,
                user_target=self.audit_user_target,
            )

            if settings.FILE_UPLOAD_APPLY_RESTRICTIONS:
                if file_size > settings.FILE_UPLOAD_MAX_SIZE:
                    logger.info(
                        "upload_ended: file size (%s) for file %s higher than the allowed max size",
                        file_size,
                        file.original_object.key,
                    )
                    validation_error = drf_exceptions.ValidationError(
                        detail="The file size is higher than the allowed max size.",
                        code="file_size_exceeded",
                    )
                else:
                    # Use improved MIME type detection combining magic bytes and file extension
                    allowed_file_mimetypes = settings.FILE_UPLOAD_ALLOWED_MIMETYPES
                    if mimetype.replace(" ", "") not in allowed_file_mimetypes:
                        logger.warning(
                            "upload_ended: mimetype not allowed %s for file %s",
                            mimetype,
                            file.original_object.key,
                        )
                        validation_error = drf_exceptions.ValidationError(
                            detail="The file type is not allowed.",
                            code="file_type_not_allowed",
                        )

            if validation_error is not None:
                self.audit_details = {
                    "validation_error": validation_error.get_codes()[0]
                }
                self._complete_file_deletion(file)
            else:
                file.upload_state = models.FileUploadStateChoices.READY
                file.mimetype = mimetype
                file.size = file_size

                if head_response["ContentType"] != mimetype:
                    logger.info(
                        "upload_ended: content type mismatch between object storage and file,"
                        " updating from %s to %s",
                        head_response["ContentType"],
                        mimetype,
                    )
                    s3_client.copy_object(
                        Bucket=bucket_name,
                        Key=file.original_object.key,
                        CopySource={
                            "Bucket": bucket_name,
                            "Key": file.original_object.key,
                        },
                        ContentType=mimetype,
                        Metadata=head_response["Metadata"],
                        MetadataDirective="REPLACE",
                    )
                observe_object(file.temporary_upload_object)
                observe_object(file.original_object, publish=True)
                file.save(update_fields=["upload_state", "mimetype", "size"])
        except Exception as e:
            logger.exception("Failed to analyze file, reverting to pending state")
            file.upload_state = models.FileUploadStateChoices.PENDING
            file.save()
            raise e

        if validation_error:
            raise validation_error

        serializer = self.get_serializer(file)

        start_audio_extraction(file.id)

        analytics.capture_event(
            analytics.AnalyticsEvent.FILE_UPLOADED,
            user=request.user,
            properties={
                "duration_seconds": file.duration_seconds,
                "mimetype": file.mimetype,
                "size": file.size,
                "id": file.id,
                # If the source is not set, it means it's a mobile recording for now
                "source": file.source
                if file.source != FileSourceChoices.UNKNOWN
                else FileSourceChoices.MOBILE_RECORDING,
            },
        )

        return drf_response.Response(serializer.data, status=drf_status.HTTP_200_OK)

    @decorators.action(
        detail=True,
        methods=["delete"],
        url_path="hard-delete",
        audit_action="file.hard_delete",
    )
    def hard_delete(self, request, *args, **kwargs):
        """
        Hard delete a file.
        """
        instance = self.get_object()
        try:
            instance.hard_delete()
        except models.File.DoesNotExist as exc:
            raise drf_exceptions.NotFound() from exc
        process_file_deletion.delay(instance.id)
        return drf_response.Response(status=drf_status.HTTP_204_NO_CONTENT)

    @decorators.action(
        detail=True,
        methods=["post"],
        audit_action="file.restore",
    )
    def restore(self, request, *args, **kwargs):
        """
        Restore a soft-deleted file if it was deleted less than x days ago.
        """
        file = self.get_object()
        try:
            file.restore()
        except models.File.DoesNotExist as exc:
            raise drf_exceptions.NotFound() from exc

        return drf_response.Response(
            {"detail": "file has been successfully restored."},
            status=drf_status.HTTP_200_OK,
        )

    def _complete_file_deletion(self, file):
        """Delete a file completely."""
        file.soft_delete()
        file.hard_delete()
        process_file_deletion.delay(file.id)

    def _authorize_subrequest(self, request, pattern):
        """
        Authorize access based on the original URL of an Nginx subrequest
        and user permissions. Returns a dictionary of URL parameters if authorized.

        The original url is passed by nginx in the "HTTP_X_ORIGINAL_URL" header.
        See corresponding ingress configuration in Helm chart and read about the
        nginx.ingress.kubernetes.io/auth-url annotation to understand how the Nginx ingress
        is configured to do this.

        Based on the original url and the logged in user, we must decide if we authorize Nginx
        to let this request go through (by returning a 200 code) or if we block it (by returning
        a 403 error). Note that we return 403 errors without any further details for security
        reasons.

        Parameters:
        - pattern: The regex pattern to extract identifiers from the URL.

        Returns:
        - A dictionary of URL parameters if the request is authorized.
        Raises:
        - PermissionDenied if authorization fails.
        """
        # Extract the original URL from the request header
        original_url = request.META.get("HTTP_X_ORIGINAL_URL")
        if not original_url:
            logger.warning("Missing HTTP_X_ORIGINAL_URL header in subrequest")
            raise drf_exceptions.PermissionDenied()

        parsed_url = urlparse(original_url)
        match = pattern.search(unquote(parsed_url.path))

        if not match:
            logger.warning(
                "Subrequest URL '%s' did not match pattern '%s'",
                parsed_url.path,
                pattern,
            )
            raise drf_exceptions.PermissionDenied()

        try:
            url_params = match.groupdict()
        except (ValueError, AttributeError) as exc:
            logger.warning("Failed to extract parameters from subrequest URL: %s", exc)
            raise drf_exceptions.PermissionDenied() from exc

        pk = url_params.get("pk")
        if not pk:
            logger.warning("File ID (pk) not found in URL parameters: %s", url_params)
            raise drf_exceptions.PermissionDenied()

        # Fetch the file and check if the user has access
        queryset = models.File.objects.all()
        # No suspicious analysis implemented yet
        # queryset = self._filter_suspicious_files(queryset, request.user)
        try:
            file = queryset.select_related("creator").get(pk=pk)
        except models.File.DoesNotExist as exc:
            logger.warning("File with ID '%s' does not exist", pk)
            raise drf_exceptions.PermissionDenied() from exc

        self.audit_target = file
        requested_bucket = url_params.get("bucket")
        if requested_bucket is None:
            requested_bucket = get_bucket_configurations()[
                "default"
            ].storage_bucket_name
        kinds = [
            models.ObjectStorageObject.Kind.ORIGINAL,
            models.ObjectStorageObject.Kind.AUDIO,
        ]
        obj = (
            file.storage_objects.filter(
                storage_bucket_name=requested_bucket,
                key=url_params["key"],
                kind__in=kinds,
            )
            .exclude(state__in=["deleted", "deleting"])
            .first()
        )
        if obj is None:
            # Pages loaded before a bucket migration still name the old bucket.
            obj = retained_copy(file, requested_bucket, url_params["key"], kinds)
        if obj is None:
            raise drf_exceptions.PermissionDenied()

        if (
            file.lifecycle_state != models.FileLifecycleStateChoices.ACTIVE
            or timezone.now()
            >= models.get_original_file_data_cutoff_datetime(
                file, include_grace_period=False
            )
        ):
            logger.warning("Audio data for file '%s' is no longer available", pk)
            raise drf_exceptions.PermissionDenied()

        user_abilities = file.get_abilities(
            request.user, access_status=permissions.get_access_status(request)
        )
        if not user_abilities.get(self.action, False):
            logger.warning(
                "User '%s' lacks permission for file '%s'", request.user.id, pk
            )
            raise drf_exceptions.PermissionDenied()

        logger.debug(
            "Subrequest authorization successful. Extracted parameters: %s", url_params
        )
        return obj, file

    @decorators.action(
        detail=False,
        methods=["get"],
        url_path="media-auth",
        audit_action="file.media.authorize",
    )
    def media_auth(self, request, *args, **kwargs):
        """
        This view is used by an Nginx subrequest to control access to a file's
        attachment file.

        When we let the request go through, we compute authorization headers that will be added to
        the request going through thanks to the nginx.ingress.kubernetes.io/auth-response-headers
        annotation. The request will then be proxied to the object storage backend who will
        respond with the file after checking the signature included in headers.
        """
        obj, file = self._authorize_subrequest(request, MEDIA_STORAGE_URL_PATTERN)

        if not file.is_ready:
            logger.warning("File '%s' is not ready", file.id)
            raise drf_exceptions.PermissionDenied()

        # Generate S3 authorization headers using the extracted URL parameters
        authorization = utils.generate_s3_authorization_headers(obj)
        # The mixin captures refusals. Log success here to use the original
        # media request's path and method.
        self.audit_skip = True
        original_path = urlparse(request.META["HTTP_X_ORIGINAL_URL"]).path
        context = audit.RequestContext.from_request(request)
        method = request.headers.get("X-Original-Method")
        if method in {"GET", "HEAD"}:
            context = replace(context, method=method)
        audit.log(
            "file.media.authorize",
            request=replace(context, path=original_path),
            target=file_target(file),
            user_target=file.creator,
            status_code=200,
        )

        return drf_response.Response(
            "authorized", headers=authorization.headers, status=200
        )


class AiJobViewSet(
    FileAuditMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """AI jobs API."""

    permission_classes = [permissions.AiJobPermission, permissions.CanProcessFiles]
    queryset = AiFileJob.objects.select_related(
        "file", "file__creator", "result_object"
    )
    serializer_class = serializers.AiJobSerializer
    throttle_classes_by_action = {
        "retry": (
            throttling.AiJobRetryThrottleBurst,
            throttling.AiJobRetryThrottleSustained,
        ),
        "create_in_docs": (
            throttling.AiJobCreateInDocsThrottleBurst,
            throttling.AiJobCreateInDocsThrottleSustained,
        ),
        "transcript": (
            throttling.AiJobResultThrottleBurst,
            throttling.AiJobResultThrottleSustained,
        ),
        "summary": (
            throttling.AiJobResultThrottleBurst,
            throttling.AiJobResultThrottleSustained,
        ),
    }

    def get_throttles(self):
        """Apply per-user limits to AI submissions and result downloads."""
        throttle_classes = self.throttle_classes_by_action.get(self.action)
        if throttle_classes:
            # DRF throttles hold request state, so instances must not be shared.
            return [throttle_class() for throttle_class in throttle_classes]
        return super().get_throttles()

    def get_audit_fields(self, status_code, error=None):
        """Record the Docs job type and webhook disposition when available."""
        fields = super().get_audit_fields(status_code, error)
        if self.action == "open_in_docs" and isinstance(self.audit_target, AiFileJob):
            fields["job_type"] = self.audit_target.type
        if self.action != "on_ai_event":
            return fields
        if fields.get("disposition") == "ignored":
            fields["outcome"] = audit.Outcome.UNKNOWN
        elif (
            fields.get("disposition") == "processed"
            and fields["callback_status"] == "failure"
        ):
            fields["outcome"] = audit.Outcome.FAILURE
        return fields

    def emit_audit_event(self, request, status_code, error=None, error_type=None):
        """Defer acknowledged callbacks to commit and audit errors immediately."""
        emit = super().emit_audit_event
        if (
            getattr(self, "action", None) == "on_ai_event"
            and status_code == drf_status.HTTP_200_OK
        ):
            transaction.on_commit(
                partial(emit, request, status_code, error, error_type), robust=True
            )
        else:
            emit(request, status_code, error, error_type)

    def get_queryset(self):
        """Restrict AI jobs to current user except webhook endpoint."""
        queryset = super().get_queryset()

        if self.action == "on_ai_event":
            return queryset

        user = self.request.user
        if not user.is_authenticated:
            return queryset.none()

        return filter_files_by_policy_cutoff(
            queryset.filter(
                file__creator=user,
                file__hard_deleted_at__isnull=True,
            ),
            policy="file_hard_delete",
            field_prefix="file__",
            comparison="gt",
        ).exclude(
            file__lifecycle_state=models.FileLifecycleStateChoices.PENDING_AUTO_HARD_DELETE
        )

    def _proxy_ai_result(self, ai_job, expected_type, content_type):
        """Proxy AI result file from storage."""
        if ai_job.type != expected_type:
            raise drf_exceptions.NotFound()

        if ai_job.status != AiJobStatusChoices.SUCCESS:
            raise drf_exceptions.ValidationError(
                {"status": "AI job is not completed yet."},
                code="ai_job_not_completed",
            )

        storage = get_storage_for_object(ai_job.result_object)
        if not storage.exists(ai_job.result_object.key):
            raise drf_exceptions.NotFound()

        try:
            content = read_stored_result(storage, ai_job.result_object.key, ai_job.type)
        except PayloadLimitExceeded as exc:
            raise drf_exceptions.ValidationError(str(exc)) from exc

        return HttpResponse(content=content, content_type=content_type, status=200)

    @decorators.action(
        detail=True,
        methods=["get"],
        url_path="summary",
        audit_action="file.ai_job.summary.read",
    )
    def summary(self, request, *args, **kwargs):
        """Return AI summary result for a summary job."""
        ai_job = self.get_object()
        return self._proxy_ai_result(
            ai_job=ai_job,
            expected_type=AiJobTypeChoices.SUMMARIZE,
            content_type="text/plain",
        )

    @decorators.action(
        detail=True,
        methods=["get"],
        url_path="transcript",
        audit_action="file.ai_job.transcript.read",
    )
    def transcript(self, request, *args, **kwargs):
        """Return AI transcript result for a transcript job."""
        ai_job = self.get_object()
        return self._proxy_ai_result(
            ai_job=ai_job,
            expected_type=AiJobTypeChoices.TRANSCRIPT,
            content_type="application/json",
        )

    def _get_docs_job(self):
        """Return the owner's job if their current profile allows Docs actions."""
        ai_job = self.get_object()
        if not get_profile_for_email(self.request.user.email).docs_integration_enabled:
            raise drf_exceptions.PermissionDenied(
                "Docs actions are disabled for this account.",
                code="docs_actions_disabled",
            )
        return ai_job

    @decorators.action(
        detail=True,
        methods=["post"],
        url_path="open-in-docs",
        audit_action="file.ai_job.docs_integration.open",
    )
    def open_in_docs(self, request, *args, **kwargs):
        """
        Tries to open the related document in the docs app.
        """
        ai_job = self._get_docs_job()
        if ai_job.status != AiJobStatusChoices.SUCCESS:
            raise drf_exceptions.ValidationError(
                {"status": "AI job is not completed yet."},
                code="ai_job_not_completed",
            )

        if not ai_job.docs_app_id:
            raise drf_exceptions.NotFound(
                {"status": "Document not available yet."},
                code="document_not_available",
            )

        return drf_response.Response(
            {"doc_url": urljoin(settings.DOCS_BASE_URL, f"docs/{ai_job.docs_app_id}/")}
        )

    @decorators.action(
        detail=True,
        methods=["post"],
        url_path="create-in-docs",
        audit_action="file.ai_job.transcript.docs_integration.create.request",
    )
    def create_in_docs(self, request, *args, **kwargs):
        """Create the transcript document in Docs synchronously."""
        ai_job = self._get_docs_job()
        if ai_job.type != AiJobTypeChoices.TRANSCRIPT:
            raise drf_exceptions.ValidationError(
                {"type": "Only transcript jobs can create a Docs document."},
                code="ai_job_create_in_docs_invalid_type",
            )

        if ai_job.status != AiJobStatusChoices.SUCCESS:
            raise drf_exceptions.ValidationError(
                {"status": "AI job is not completed yet."},
                code="ai_job_not_completed",
            )

        if ai_job.docs_app_id:
            raise drf_exceptions.ValidationError(
                {"docs_app_id": "AI job is already associated with a document."},
                code="document_already_exists",
            )

        try:
            create_document_in_docs(ai_job.id)
        except DocumentCreationAlreadyInProgress as exc:
            raise drf_exceptions.ValidationError(
                {"docs_app_id": "Document creation is already in progress."},
                code="document_creation_in_progress",
            ) from exc

        ai_job.refresh_from_db()
        if ai_job.docs_app_id is None:
            raise RuntimeError(
                "ai_file_job.docs_app_id cannot be None after a successful creation"
            )
        return drf_response.Response(
            {"doc_url": urljoin(settings.DOCS_BASE_URL, f"docs/{ai_job.docs_app_id}/")},
            status=drf_status.HTTP_201_CREATED,
        )

    @decorators.action(
        detail=True,
        methods=["post"],
        url_path="retry",
        audit_action="file.ai_job.transcript.retry",
    )
    # pylint: disable=too-many-branches
    def retry(self, request, *args, **kwargs):  # noqa: PLR0912, R0912
        """Retry a transcript job."""
        ai_job = self.get_object()
        serializer = serializers.AiJobRetrySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        options = serializer.validated_data
        language = options["language"]
        count_changed = (
            options.get("participant_count", ai_job.participant_count)
            != ai_job.participant_count
        )
        file = ai_job.file

        if ai_job.type != AiJobTypeChoices.TRANSCRIPT:
            raise drf_exceptions.ValidationError(
                {"type": "Only transcript jobs can be retried."},
                code="ai_job_retry_invalid_type",
            )

        if (
            ai_job.status == AiJobStatusChoices.SUCCESS
            and language == ai_job.language
            and not count_changed
        ):
            raise drf_exceptions.ValidationError(
                {
                    "language": "Cannot retry with the same language when job is successful."
                },
                code="ai_job_retry_same_language",
            )

        if (
            file.audio_extraction_state
            == models.FileAudioExtractionStateChoices.AUDIO_EXTRACTION_FAILED
        ):
            raise drf_exceptions.ValidationError(
                {"state": "Cannot retry when audio extraction has failed."},
                code="ai_job_retry_audio_extraction_failed",
            )

        if (
            settings.FILE_UPLOAD_APPLY_RESTRICTIONS
            and file.audio_extraction_state
            == models.FileAudioExtractionStateChoices.EXTRACTION_DONE
        ):
            max_duration_seconds = settings.FILE_UPLOAD_MEDIA_MAX_DURATION_SECONDS

            if (
                file.duration_seconds is None
                or file.duration_seconds > max_duration_seconds
            ):
                logger.warning("File duration exceeds maximum allowed")
                raise drf_exceptions.ValidationError(
                    {
                        "file": "Cannot retry the file duration is above the allowed max duration."
                    },
                    code="file_too_long",
                )

        has_pending_transcript_job = AiFileJob.objects.filter(
            file_id=ai_job.file_id,
            type=AiJobTypeChoices.TRANSCRIPT,
            status=AiJobStatusChoices.PENDING,
        ).exists()

        if has_pending_transcript_job:
            raise drf_exceptions.ValidationError(
                {"state": "Cannot retry when there is a pending job already."},
                code="ai_job_retry_pending",
            )

        if ai_job.file.lifecycle_state != models.FileLifecycleStateChoices.ACTIVE:
            raise drf_exceptions.ValidationError(
                {"state": "Cannot retry when file is not in active state."},
                code="ai_job_retry_file_not_active",
            )

        if (
            file.audio_extraction_state
            != models.FileAudioExtractionStateChoices.EXTRACTION_DONE
        ):
            raise drf_exceptions.ValidationError(
                {"state": "Cannot retry before audio validation has succeeded."},
                code="ai_job_retry_audio_not_validated",
            )

        try:
            reserved_job = create_transcription_job(
                ai_job.file_id, allow_pending=False, **options
            )
        except TranscriptionAlreadyPending as exc:
            raise drf_exceptions.ValidationError(
                {"state": str(exc)}, code="ai_job_retry_pending"
            ) from exc
        except ValueError as exc:
            raise drf_exceptions.ValidationError(
                {"state": str(exc)}, code="ai_job_retry_audio_not_validated"
            ) from exc
        self.audit_details = {
            "new_ai_job_id": str(reserved_job.pk),
            "language": {"from": ai_job.language, "to": reserved_job.language},
            "language_changed": ai_job.language != reserved_job.language,
        }
        if "participant_count" in options:
            self.audit_details["participant_count"] = {
                "from": ai_job.participant_count,
                "to": reserved_job.participant_count,
            }
        try:
            new_ai_job_id = call_transcribe_service(reserved_job.id)
        except DefinitiveHTTPError, ValueError:
            new_ai_job_id = reserved_job.id
        except RetryableHTTPError:
            reserved_job.refresh_from_db()
            if reserved_job.status != AiJobStatusChoices.PENDING:
                raise
            # Direct task calls cannot publish Celery autoretries. Continue the
            # same job asynchronously, counting this failed submission attempt.
            transaction.on_commit(
                lambda: call_transcribe_service.apply_async(
                    args=[reserved_job.id],
                    retries=1,
                    countdown=settings.CELERY_TASK_RETRY_BACKOFF_SECONDS,
                )
            )
            new_ai_job_id = reserved_job.id
        new_ai_job = get_object_or_404(AiFileJob, id=new_ai_job_id)
        return drf_response.Response(
            self.serializer_class(new_ai_job, context={"request": request}).data,
            status=drf_status.HTTP_201_CREATED,
        )

    @decorators.action(
        detail=False,
        methods=["post"],
        url_path="webhook",
        parser_classes=[BoundedWebhookJSONParser, BoundedWebhookMultiPartParser],
        authentication_classes=[AiWebhookAuthentication],
        permission_classes=[permissions.TranscribeWebhookPermission],
        audit_action="webhook.ai_service.process",
    )
    @transaction.atomic
    def on_ai_event(self, request):
        """Handle incoming hook events for recordings."""

        try:
            payload = webhook_models.webhook_payload_adapter.validate_python(
                request.data
            )
        except ValidationError:
            logger.warning("Invalid AI webhook payload")
            raise drf_exceptions.ValidationError("Invalid webhook payload") from None

        self.audit_details = {
            "job_type": payload.type,
            "callback_status": payload.status,
        }
        # IDs are opaque, but audit only identifier-shaped values so a callback
        # cannot place a signed URL or other free text in this field.
        if re.fullmatch(r"[A-Za-z0-9._-]{1,255}", payload.job_id):
            self.audit_details["summary_job_id"] = payload.job_id
        # Read the job state only after any earlier webhook has committed.
        utils.acquire_transaction_lock(f"ai-job-webhook:{payload.job_id}")
        ai_file_job = (
            AiFileJob.objects.select_for_update()
            .filter(remote_job_id=payload.job_id)
            .first()
        )
        if not ai_file_job:
            self.audit_details.update(
                disposition="ignored", ignore_reason="job_not_found"
            )
            return drf_response.Response(
                {"message": "No AI file job found for job ID, ignoring."},
            )
        self.audit_target = ai_file_job
        self.audit_actor = ai_file_job.file.creator
        self.audit_details["job_type"] = ai_file_job.type
        if ai_file_job.status in {
            AiJobStatusChoices.SUCCESS,
            AiJobStatusChoices.FAILED,
        }:
            self.audit_details.update(
                disposition="ignored",
                ignore_reason="job_already_terminal",
                job_status=ai_file_job.status,
            )
            return drf_response.Response(
                {
                    "message": f"AI file job already in {ai_file_job.status} state, ignoring."
                },
            )

        if isinstance(payload, webhook_models.TranscribeWebhookSuccessPayload):
            handle_transcript_received.apply_async(
                args=[payload.job_id, payload.transcription_data_url]
            )
        elif (
            isinstance(payload, webhook_models.TranscribeWebhookFailurePayload)
            and payload.error_code == "no_audio_in_file"
        ):
            handle_transcript_received.apply_async(args=[payload.job_id, None])
        elif isinstance(payload, webhook_models.SummarizeWebhookSuccessPayload):
            store_summary.apply_async(args=[payload.job_id, payload.summary_data_url])
        elif isinstance(
            payload,
            (
                webhook_models.SummarizeWebhookFailurePayload,
                webhook_models.TranscribeWebhookFailurePayload,
            ),
        ):
            reason = models.AiJobFailureReasonChoices.UNKNOWN_FAILURE
            if (
                isinstance(payload, webhook_models.TranscribeWebhookFailurePayload)
                and payload.error_code == "media_duration_too_long"
            ):
                reason = models.AiJobFailureReasonChoices.AUDIO_TOO_LONG
            ai_file_job.mark_failed(reason)
            if isinstance(payload, webhook_models.TranscribeWebhookFailurePayload):
                analytics.capture_event(
                    analytics.AnalyticsEvent.TRANSCRIPT_GENERATION_FAILURE,
                    user=ai_file_job.file.creator,
                    properties={
                        "generation_time_seconds": (
                            timezone.now() - ai_file_job.created_at
                        ).total_seconds(),
                        "ai_file_job_id": ai_file_job.id,
                        "file_id": ai_file_job.file.id,
                        "error_code": payload.error_code,
                    },
                )

        else:
            raise NotImplementedError()

        self.audit_details["disposition"] = "processed"
        return drf_response.Response(
            {"message": "Event processed."},
        )
