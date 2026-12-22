"""
Tests for files API endpoint in dictaphone's core app: create
"""

from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

from django.conf import settings as django_settings
from django.db import connections
from django.utils import timezone

import pytest
from freezegun import freeze_time
from lasuite.future.logging.audit.testing import capture_audit, find_events
from rest_framework import status
from rest_framework.test import APIClient

from core import factories
from core.configuration import clear_configuration_cache
from core.models import File, FileUploadStateChoices

pytestmark = pytest.mark.django_db


def test_api_files_create_anonymous():
    """Anonymous users should not be allowed to create files."""
    response = APIClient().post(
        "/api/v1.0/files/",
        {
            "title": "My file",
            "duration_seconds": 1,
        },
    )

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert not File.objects.exists()


@pytest.mark.parametrize("legacy_payload", [{}, {"type": "audio_recording"}])
@pytest.mark.parametrize("personal_data", [False, True])
def test_api_files_create_authenticated_success(
    legacy_payload, personal_data, settings
):
    """
    Authenticated users should be able to create files and should automatically be declared
    as the owner of the newly created file.
    """
    settings.AUDIT_LOG_PERSONAL_DATA = personal_data
    user = factories.UserFactory()

    client = APIClient()
    client.force_login(user)

    with capture_audit() as events:
        response = client.post(
            "/api/v1.0/files/",
            {
                "title": "my file",
                "filename": "my_file.ogg",
                "duration_seconds": 1,
                **legacy_payload,
            },
            format="json",
        )
    [event] = find_events(events, "file.upload.authorize")
    assert event["event"]["outcome"] == "success"
    assert event["entity"]["target"]["id"] == response.json()["id"]
    assert event["user"]["target"]["id"] == str(user.pk)
    assert event["lasuite"]["user_target"]["sub"] == user.sub
    assert event["user"]["target"].get("email") == (
        user.email if personal_data else None
    )

    assert response.status_code == 201, response.json()
    file = File.objects.get()
    assert file.title == "my file"
    assert response.json()["type"] == "audio_recording"
    assert not hasattr(file, "type")
    assert file.creator == user
    assert file.language == "fr"
    assert file.participant_count is None
    assert file.upload_state == FileUploadStateChoices.PENDING


def test_api_files_create_authenticated_with_custom_language():
    """Authenticated users should be able to set file language at creation."""
    user = factories.UserFactory()

    client = APIClient()
    client.force_login(user)

    response = client.post(
        "/api/v1.0/files/",
        {
            "title": "my file",
            "filename": "my_file.ogg",
            "duration_seconds": 1,
            "language": "en",
        },
        format="json",
    )

    assert response.status_code == 201, response.json()
    file = File.objects.get()
    assert file.language == "en"
    assert response.json()["language"] == "en"


@pytest.mark.parametrize(
    "count,expected_status,max_count",
    [
        (None, 201, None),
        (1, 201, None),
        (20, 201, None),
        (21, 400, None),
        (0, 400, None),
        (-1, 400, None),
        (1.5, 400, None),
        (True, 400, None),
        (25, 201, 25),
        (26, 400, 25),
    ],
)
def test_api_files_create_participant_count(
    settings, count, expected_status, max_count
):
    """File creation accepts a positive whole participant count up to the configured cap."""
    if max_count is not None:
        settings.RECORDING_MAX_PARTICIPANT_COUNT = max_count

    client = APIClient()
    client.force_login(factories.UserFactory())

    response = client.post(
        "/api/v1.0/files/",
        {
            "filename": "recording.ogg",
            "duration_seconds": 1,
            "participant_count": count,
        },
        format="json",
    )

    assert response.status_code == expected_status
    if expected_status == 201:
        assert File.objects.get().participant_count == count
        assert response.data["participant_count"] == count
    else:
        assert "participant_count" in response.data
        assert not File.objects.exists()


def test_api_files_create_file_authenticated_no_filename():
    """
    Creating a file file without providing a filename should fail.
    """
    user = factories.UserFactory()

    client = APIClient()
    client.force_login(user)

    response = client.post(
        "/api/v1.0/files/",
        {
            "title": "my file",
            "duration_seconds": 1,
        },
        format="json",
    )
    assert response.status_code == 400
    assert response.json() == {"filename": ["This field is required."]}


def test_api_files_create_file_authenticated_success(monkeypatch):
    """
    Authenticated users should be able to create a file file and must provide a filename.
    """
    monkeypatch.setitem(
        django_settings.S3_BUCKET_CONFIGURATIONS["default"],
        "upload_acl",
        "private",
    )
    clear_configuration_cache()

    user = factories.UserFactory()

    client = APIClient()
    client.force_login(user)

    now = timezone.now()
    with freeze_time(now):
        response = client.post(
            "/api/v1.0/files/",
            {
                "title": "Eiffle tower",
                "duration_seconds": 1,
                "filename": "file.ogg",
            },
            format="json",
        )
    assert response.status_code == 201
    file = File.objects.get()
    assert file.title == "Eiffle tower"
    assert file.filename == "file.ogg"

    response_data = response.json()
    assert response_data["creator"] is not None, response_data
    assert response_data["acl"] == "private"

    assert response.json().get("policy") is not None

    policy = response.json()["policy"]
    policy_parsed = urlparse(policy)

    assert policy_parsed.scheme == "http"
    assert policy_parsed.netloc == "localhost:9000"
    assert policy_parsed.path == f"/dictaphone-media-storage/tmp/files/{file.id!s}.ogg"

    query_params = parse_qs(policy_parsed.query)

    assert query_params.pop("X-Amz-Algorithm") == ["AWS4-HMAC-SHA256"]
    assert query_params.pop("X-Amz-Credential") == [
        f"dictaphone-default/{now.strftime('%Y%m%d')}/local/s3/aws4_request"
    ]
    assert query_params.pop("X-Amz-Date") == [now.strftime("%Y%m%dT%H%M%SZ")]
    assert query_params.pop("X-Amz-Expires") == ["60"]
    assert query_params.pop("X-Amz-SignedHeaders") == ["host;x-amz-acl"]
    assert query_params.pop("X-Amz-Signature") is not None

    assert len(query_params) == 0


def test_api_files_create_file_authenticated_extension_not_allowed():
    """
    Creating a file file with an extension not allowed should fail.
    """
    user = factories.UserFactory()
    client = APIClient()
    client.force_login(user)
    response = client.post(
        "/api/v1.0/files/",
        {
            "title": "Paris tower",
            "duration_seconds": 1,
            "filename": "file.notallowed",
        },
        format="json",
    )
    assert response.status_code == 400
    assert response.json() == {"filename": ["This file extension is not allowed."]}


def test_api_files_create_file_authenticated_extension_case_insensitive():
    """
    Creating a file file with an extension, no matter the case used, should be allowed.
    """
    user = factories.UserFactory()
    client = APIClient()
    client.force_login(user)
    response = client.post(
        "/api/v1.0/files/",
        {
            "duration_seconds": 1,
            "filename": "file.mp4",
        },
        format="json",
    )
    assert response.status_code == 201, response.json()
    file = File.objects.get()
    assert file.title == "file"


def test_api_files_create_file_authenticated_not_checking_extension(settings):
    """
    Creating a file with an extension not allowed should not fail when restrictions are disabled.
    """
    settings.FILE_UPLOAD_APPLY_RESTRICTIONS = False
    user = factories.UserFactory()
    client = APIClient()
    client.force_login(user)
    response = client.post(
        "/api/v1.0/files/",
        {
            "duration_seconds": 1,
            "filename": "file.notallowed",
        },
        format="json",
    )
    assert response.status_code == 201, response.json()
    file = File.objects.get()
    assert file.title == "file"


def test_api_files_create_file_authenticated_no_extension_but_checking_it_should_fail(
    settings,
):
    """
    Creating a file without an extension but checking the extension should fail.
    """
    settings.FILE_UPLOAD_APPLY_RESTRICTIONS = True
    user = factories.UserFactory()
    client = APIClient()
    client.force_login(user)
    response = client.post(
        "/api/v1.0/files/",
        {
            "duration_seconds": 1,
            "filename": "file",
        },
        format="json",
    )
    assert response.status_code == 400
    assert response.json() == {"filename": ["This file extension is not allowed."]}


def test_api_files_create_file_authenticated_hidden_file_but_checking_extension_should_fail(
    settings,
):
    """
    Creating a hidden file (starting with a dot) but checking the extension should fail.
    """
    settings.FILE_UPLOAD_APPLY_RESTRICTIONS = True
    user = factories.UserFactory()
    client = APIClient()
    client.force_login(user)
    response = client.post(
        "/api/v1.0/files/",
        {
            "duration_seconds": 1,
            "filename": ".file",
        },
    )

    assert response.status_code == 400
    assert response.json() == {"filename": ["This file extension is not allowed."]}


def test_api_files_create_file_too_many(
    settings,
):
    """
    Pending and deleted files do not consume slots; retained uploads do.
    """
    settings.FILE_UPLOAD_APPLY_RESTRICTIONS = True
    settings.FILE_UPLOAD_MAX_COUNT_BY_USER = 1

    user = factories.UserFactory()
    client = APIClient()
    client.force_login(user)
    response = client.post(
        "/api/v1.0/files/",
        {
            "duration_seconds": 1,
            "filename": "1.ogg",
        },
    )

    assert response.status_code == 201
    first_file = File.objects.get(pk=response.json()["id"])

    # The first upload is still pending and must not block another creation.
    response = client.post(
        "/api/v1.0/files/",
        {
            "duration_seconds": 1,
            "filename": "pending.ogg",
        },
    )
    assert response.status_code == 201

    first_file.upload_state = "ready"
    first_file.save(update_fields=["upload_state"])

    response = client.post(
        "/api/v1.0/files/",
        {
            "duration_seconds": 1,
            "filename": "2.ogg",
        },
    )

    assert response.status_code == 400
    assert response.json() == {
        "type": ["You have reached the maximum number of files for this type."]
    }
    assert File.objects.count() == 2

    first_file.soft_delete()
    response = client.post(
        "/api/v1.0/files/",
        {
            "duration_seconds": 1,
            "filename": "after-deletion.ogg",
        },
    )
    assert response.status_code == 201


def test_api_files_create_force_id_success():
    """It should be possible to force the file ID when creating a   file."""
    user = factories.UserFactory()
    client = APIClient()
    client.force_login(user)

    forced_id = uuid4()

    response = client.post(
        "/api/v1.0/files/",
        {
            "id": str(forced_id),
            "title": "my file",
            "duration_seconds": 1,
            "filename": "my_file.ogg",
        },
        format="json",
    )

    assert response.status_code == 201, response.json()
    files = File.objects.all()
    assert len(files) == 1
    assert files[0].id == forced_id


def test_api_files_create_force_id_existing():
    """
    It should not be possible to use the ID of an existing file when forcing ID on creation.
    """
    user = factories.UserFactory()
    client = APIClient()
    client.force_login(user)

    file = factories.FileFactory()

    response = client.post(
        "/api/v1.0/files/",
        {
            "id": str(file.id),
            "title": "my file",
            "duration_seconds": 1,
            "filename": "my_file.ogg",
        },
        format="json",
    )

    assert response.status_code == 400
    assert response.json() == {
        "id": ["A file with this ID already exists. You cannot override it."]
    }


@pytest.mark.django_db(transaction=True)
def test_api_files_create_file_race_condition():
    """
    It should be possible to create several files at the same time
    without causing any race conditions or data integrity issues.
    """

    def create_file(title):
        try:
            user = factories.UserFactory()
            client = APIClient()
            client.force_login(user)
            return client.post(
                "/api/v1.0/files/",
                {
                    "title": title,
                    "duration_seconds": 1,
                    "filename": "my_file.ogg",
                },
                format="json",
            )
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        future1 = executor.submit(create_file, "my item 1")
        future2 = executor.submit(create_file, "my item 2")

        response1 = future1.result()
        response2 = future2.result()

        assert response1.status_code == 201
        assert response2.status_code == 201
