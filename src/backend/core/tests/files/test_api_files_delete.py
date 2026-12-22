"""
Tests for files API endpoint in dictaphone's core app: delete
"""

import pytest
from lasuite.future.logging.audit.testing import capture_audit, find_events
from rest_framework.test import APIClient

from core import factories, models

pytestmark = pytest.mark.django_db


def test_api_files_delete_anonymous():
    """Anonymous users should not be allowed to destroy a file."""
    file = factories.FileFactory()
    existing_files = models.File.objects.all().count()

    response = APIClient().delete(
        f"/api/v1.0/files/{file.id!s}/",
    )

    assert response.status_code == 401
    assert models.File.objects.count() == existing_files


def test_api_files_delete_authenticated_owner():
    """
    Authenticated users should be able to delete a file they own.
    """
    user = factories.UserFactory()

    client = APIClient()
    client.force_login(user)

    file = factories.FileFactory(creator=user)

    with capture_audit() as events:
        response = client.delete(
            f"/api/v1.0/files/{file.id}/",
        )
    [event] = find_events(events, "file.soft_delete")
    assert event["event"]["outcome"] == "success"
    assert event["entity"]["target"]["id"] == str(file.pk)
    assert event["user"]["target"]["id"] == str(user.pk)

    assert response.status_code == 204

    # Make sure it is only a soft delete
    file.refresh_from_db()
    assert file.deleted_at is not None
