"""
Test file uploads API endpoint for users in dictaphone's core app.
"""

from datetime import timedelta
from io import BytesIO
from unittest import mock
from urllib.parse import quote, urlparse

from django.core.files.storage import default_storage
from django.utils import timezone

import pytest
import requests
from freezegun import freeze_time
from lasuite.future.logging.audit.testing import capture_audit, find_events
from rest_framework.test import APIClient

from core import factories, models
from core.configuration import get_bucket_configurations
from core.storage import get_storage_for_object

pytestmark = pytest.mark.django_db


def test_media_auth_refuses_untracked_key_for_authorized_file():
    """A valid file UUID cannot authorize an object absent from its registry."""
    file = factories.FileFactory(update_upload_state="ready")
    client = APIClient()
    client.force_login(file.creator)
    with (
        mock.patch("core.api.viewsets.utils.generate_s3_authorization_headers") as sign,
        capture_audit() as events,
    ):
        response = client.get(
            "/api/v1.0/files/media-auth/",
            HTTP_X_ORIGINAL_URL=(
                f"http://localhost/media/{file.original_object.storage_bucket_name}/"
                f"files/{file.pk}.untracked"
            ),
        )
    assert response.status_code == 403
    sign.assert_not_called()
    [authorization] = find_events(events, "file.media.authorize")
    assert authorization["lasuite"]["outcome"] == "denied"
    assert authorization["user"]["target"]["id"] == str(file.creator_id)
    assert authorization["url"]["path"] == "/api/v1.0/files/media-auth/"


def test_media_auth_signs_persisted_key_after_filename_change():
    """Authorization follows the object reference rather than filename derivation."""
    file = factories.FileFactory(filename="recording.ogg", update_upload_state="ready")
    file.filename = "renamed.mp3"
    file.save()
    client = APIClient()
    client.force_login(file.creator)
    with mock.patch(
        "core.api.viewsets.utils.generate_s3_authorization_headers"
    ) as sign:
        sign.return_value.headers = {}
        response = client.get(
            "/api/v1.0/files/media-auth/",
            HTTP_X_ORIGINAL_URL=(
                f"http://localhost/media/{file.original_object.storage_bucket_name}/"
                f"{file.original_object.key}"
            ),
        )
    assert response.status_code == 200
    assert sign.call_args.args[0].pk == file.original_object_id


@pytest.mark.parametrize(
    ("change", "authorized"),
    [
        (None, True),
        ("deadline_passed", False),
        ("unpublished_reservation", False),
        ("authoritative_deleting", False),
        ("other_authoritative", False),
    ],
)
def test_media_auth_signs_retained_copy_after_bucket_migration(change, authorized):
    """URLs naming the pre-migration bucket keep working while the copy is retained."""
    file = factories.FileFactory(update_upload_state="ready")
    current = file.original_object
    now = timezone.now()
    copy = file.storage_objects.create(
        file_identifier=file.pk,
        kind=current.kind,
        storage_bucket_name="previous-bucket",
        key=current.key,
        state=models.ObjectStorageObject.State.DELETING,
        checksum_source="migration",
        etag=str(current.pk),
        published_at=now,
        metadata_checked_at=now + timedelta(hours=1),
    )
    if change == "deadline_passed":
        copy.metadata_checked_at = now - timedelta(seconds=1)
    elif change == "unpublished_reservation":
        copy.published_at = None
    elif change == "other_authoritative":
        copy.etag = str(factories.FileFactory().original_object_id)
    elif change == "authoritative_deleting":
        current.state = models.ObjectStorageObject.State.DELETING
        current.save()
    copy.save()
    client = APIClient()
    client.force_login(file.creator)
    with mock.patch(
        "core.api.viewsets.utils.generate_s3_authorization_headers"
    ) as sign:
        sign.return_value.headers = {}
        response = client.get(
            "/api/v1.0/files/media-auth/",
            HTTP_X_ORIGINAL_URL=f"http://localhost/media/previous-bucket/{current.key}",
        )
    assert response.status_code == (200 if authorized else 403)
    if authorized:
        assert sign.call_args.args[0].pk == copy.pk
    else:
        sign.assert_not_called()


def test_api_files_media_auth_anonymous_not_authorized():
    """Anonymous users should not be allowed to retrieve a file"""
    file = factories.FileFactory(
        update_upload_state=models.FileUploadStateChoices.READY,
    )

    original_url = f"http://localhost/media/{file.original_object.key:s}"
    response = APIClient().get(
        "/api/v1.0/files/media-auth/", HTTP_X_ORIGINAL_URL=original_url
    )

    assert response.status_code == 401


def test_api_files_media_get_own():
    """
    Authenticated user should be allowed to retrieve their own file.
    """
    user = factories.UserFactory()

    file = factories.FileFactory(
        update_upload_state=models.FileUploadStateChoices.READY,
        creator=user,
    )

    client = APIClient()
    client.force_login(user)

    get_storage_for_object(file.original_object).save(
        file.original_object.key,
        BytesIO(b"my prose"),
    )

    original_url = f"http://localhost/media/{file.original_object.key:s}"
    now = timezone.now()
    with freeze_time(now):
        response = client.get(
            "/api/v1.0/files/media-auth/", HTTP_X_ORIGINAL_URL=original_url
        )

    assert response.status_code == 200

    authorization = response["Authorization"]
    assert "AWS4-HMAC-SHA256 Credential=" in authorization
    assert (
        "SignedHeaders=host;x-amz-content-sha256;x-amz-date, Signature="
        in authorization
    )
    assert response["X-Amz-Date"] == now.strftime("%Y%m%dT%H%M%SZ")

    bucket_configuration = get_bucket_configurations()["default"]
    endpoint_url = bucket_configuration.endpoint_url
    s3_url = urlparse(endpoint_url)
    file_url = (
        f"{endpoint_url:s}/{bucket_configuration.storage_bucket_name}/"
        f"{file.original_object.key:s}"
    )
    response = requests.get(
        file_url,
        headers={
            "authorization": authorization,
            "x-amz-date": response["x-amz-date"],
            "x-amz-content-sha256": response["x-amz-content-sha256"],
            "Host": f"{s3_url.hostname:s}:{s3_url.port:d}",
        },
        timeout=1,
    )
    assert response.content.decode("utf-8") == "my prose"


@pytest.mark.parametrize(
    "rejecting_status",
    [models.FileUploadStateChoices.PENDING, models.FileUploadStateChoices.ANALYZING],
)
def test_api_files_media_auth_rejects(rejecting_status):
    """
    Users who have a specific access to a file, whatever the role, should not be able to
    retrieve related attachments if the file is not ready.
    """
    user = factories.UserFactory()
    client = APIClient()
    client.force_login(user)

    file = factories.FileFactory(
        upload_state=rejecting_status,
        creator=user,
    )

    key = file.original_object.key

    original_url = quote(f"http://localhost/media/{key:s}")
    response = client.get(
        "/api/v1.0/files/media-auth/", HTTP_X_ORIGINAL_URL=original_url
    )

    assert response.status_code == 403


def test_api_files_media_auth_own_file_deleted():
    """
    This function tests the access restrictions on deleted files through the media
    authorization API endpoint. It ensures that a user can retrieve a file that is soft deleted.
    """
    user = factories.UserFactory()

    file = factories.FileFactory(
        update_upload_state=models.FileUploadStateChoices.READY,
        creator=user,
    )

    client = APIClient()
    client.force_login(user)

    default_storage.save(
        file.original_object.key,
        BytesIO(b"my prose"),
    )
    file.soft_delete()

    original_url = f"http://localhost/media/{file.original_object.key:s}"
    response = client.get(
        "/api/v1.0/files/media-auth/", HTTP_X_ORIGINAL_URL=original_url
    )

    assert response.status_code == 200


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("owner", [False, True])
def test_api_files_media_auth_transcoded_audio(legacy, owner):
    """Both transcoded key formats pass media authorization only for the owner."""
    file = factories.FileFactory(
        update_upload_state=models.FileUploadStateChoices.READY,
    )
    job = models.AudioJob.objects.create(
        file=file,
        mode=models.AudioJobModeChoices.TRANSCODING,
        status=models.AudioJobStatusChoices.SUCCESS,
    )
    if legacy:
        job.output_object.key = f"files/{file.pk}.audio.ogg"
        job.output_object.save()
    client = APIClient()
    client.force_login(file.creator if owner else factories.UserFactory())
    response = client.get(
        "/api/v1.0/files/media-auth/",
        HTTP_X_ORIGINAL_URL=(
            f"http://localhost/media/{job.output_object.storage_bucket_name}/"
            f"{job.output_object.key}"
        ),
    )
    assert response.status_code == (200 if owner else 403)


@pytest.mark.parametrize("seconds_before_cutoff", [1, 0, -1])
def test_api_files_media_auth_enforces_audio_cutoff(seconds_before_cutoff):
    """Media access ends at the audio deadline, even before storage cleanup runs."""
    file = factories.FileFactory(
        update_upload_state=models.FileUploadStateChoices.READY,
    )
    cutoff = file.configuration.original_file_data_delete_at
    client = APIClient()
    client.force_login(file.creator)
    with (
        freeze_time(cutoff - timedelta(seconds=seconds_before_cutoff)),
        mock.patch(
            "core.api.viewsets.utils.generate_s3_authorization_headers"
        ) as sign_headers,
    ):
        sign_headers.return_value.headers = {}
        response = client.get(
            "/api/v1.0/files/media-auth/",
            HTTP_X_ORIGINAL_URL=(
                f"http://localhost/media/{file.original_object.storage_bucket_name}/"
                f"{file.original_object.key}"
            ),
        )
    if seconds_before_cutoff > 0:
        assert response.status_code == 200
        sign_headers.assert_called_once()
    else:
        assert response.status_code == 403
        sign_headers.assert_not_called()


@pytest.mark.parametrize(
    "lifecycle_state",
    [state for state in models.FileLifecycleStateChoices if state != "active"],
)
def test_api_files_media_auth_rejects_unavailable_audio(lifecycle_state):
    """A non-active audio lifecycle must prevent media signing before the cutoff."""
    file = factories.FileFactory(
        update_upload_state=models.FileUploadStateChoices.READY,
    )
    models.File.objects.filter(pk=file.pk).update(lifecycle_state=lifecycle_state)
    client = APIClient()
    client.force_login(file.creator)
    with mock.patch(
        "core.api.viewsets.utils.generate_s3_authorization_headers"
    ) as sign_headers:
        response = client.get(
            "/api/v1.0/files/media-auth/",
            HTTP_X_ORIGINAL_URL=f"http://localhost/media/{file.original_object.key}",
        )
    assert response.status_code == 403
    sign_headers.assert_not_called()


@pytest.mark.parametrize("range_headers", [{}, {"Range": "bytes=1024-"}])
def test_media_auth_audits_success(range_headers):
    """Audit successful authorizations for full and partial media requests."""
    file = factories.FileFactory(
        update_upload_state=models.FileUploadStateChoices.READY
    )
    client = APIClient()
    client.force_login(file.creator)
    media_path = (
        f"/media/{file.original_object.storage_bucket_name}/{file.original_object.key}"
    )
    media_url = f"http://localhost{media_path}"

    with (
        capture_audit() as events,
        mock.patch("core.api.viewsets.utils.generate_s3_authorization_headers") as sign,
    ):
        sign.return_value.headers = {}
        response = client.get(
            "/api/v1.0/files/media-auth/",
            HTTP_X_ORIGINAL_URL=media_url,
            headers=range_headers,
        )

    assert response.status_code == 200
    [authorization] = find_events(events, "file.media.authorize")
    assert authorization["entity"]["target"]["id"] == str(file.id)
    assert authorization["user"]["target"]["id"] == str(file.creator_id)
    assert authorization["http"]["response"]["status_code"] == 200
    assert authorization["url"]["path"] == media_path
