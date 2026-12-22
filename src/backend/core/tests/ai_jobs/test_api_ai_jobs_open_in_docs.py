"""Tests for AI job open-in-docs API endpoint."""

import json
from unittest.mock import Mock, patch

import pytest
import requests
from lasuite.future.logging.audit.testing import capture_audit, find_events
from rest_framework import status
from rest_framework.test import APIClient

from core import factories
from core.models import AiJobStatusChoices, AiJobTypeChoices
from core.tasks.file import DocumentCreationAlreadyInProgress

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    ("action", "docs_app_id"),
    [("open-in-docs", "existing-doc-id"), ("create-in-docs", None)],
)
def test_docs_actions_are_forbidden_for_disabled_profile(settings, action, docs_app_id):
    """Direct API requests cannot bypass a tenant's Docs setting."""
    settings.DOCS_INTEGRATION_ENABLED = True
    settings.DATA_POLICY_CONFIGURATIONS = {
        "default": {"default": True},
        "partner": {
            "domains": ["partner.example"],
            "docs_integration_enabled": False,
        },
    }
    user = factories.UserFactory(email="person@partner.example")
    job = factories.AiFileJobFactory(
        file__creator=user,
        type=AiJobTypeChoices.TRANSCRIPT,
        status=AiJobStatusChoices.SUCCESS,
        docs_app_id=docs_app_id,
    )
    client = APIClient()
    client.force_login(user)

    with patch("core.api.viewsets.create_document_in_docs") as create_document:
        response = client.post(f"/api/v1.0/ai-jobs/{job.id}/{action}/")

    assert response.status_code == status.HTTP_403_FORBIDDEN
    create_document.assert_not_called()


def test_api_ai_jobs_open_in_docs_anonymous_not_allowed():
    """Anonymous users should not be allowed to open docs integration."""
    ai_job = factories.AiFileJobFactory(status=AiJobStatusChoices.SUCCESS)

    with capture_audit() as events:
        response = APIClient().post(f"/api/v1.0/ai-jobs/{ai_job.id}/open-in-docs/")

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    [event] = find_events(events, "file.ai_job.docs_integration.open")
    assert event["lasuite"]["outcome"] == "denied"
    assert "job_type" not in event["lasuite"].get("details", {})
    assert "entity" not in event


def test_api_ai_jobs_open_in_docs_not_completed_bad_request():
    """Unfinished jobs should be rejected."""
    user = factories.UserFactory()
    ai_job = factories.AiFileJobFactory(
        file__creator=user,
        type=AiJobTypeChoices.TRANSCRIPT,
        status=AiJobStatusChoices.PENDING,
    )

    client = APIClient()
    client.force_login(user)

    response = client.post(f"/api/v1.0/ai-jobs/{ai_job.id}/open-in-docs/")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json() == {"status": "AI job is not completed yet."}


def test_api_ai_jobs_open_in_docs_missing_docs_id_not_found():
    """Completed jobs without docs id should return not found."""
    user = factories.UserFactory()
    ai_job = factories.AiFileJobFactory(
        file__creator=user,
        type=AiJobTypeChoices.TRANSCRIPT,
        status=AiJobStatusChoices.SUCCESS,
        docs_app_id=None,
    )

    client = APIClient()
    client.force_login(user)

    response = client.post(f"/api/v1.0/ai-jobs/{ai_job.id}/open-in-docs/")

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json() == {"status": "Document not available yet."}


@pytest.mark.parametrize("job_type", AiJobTypeChoices.values)
def test_api_ai_jobs_open_in_docs_returns_url_when_docs_id_exists(settings, job_type):
    """Completed jobs with docs id should return docs URL."""
    settings.DOCS_BASE_URL = "https://docs.example.com/"

    user = factories.UserFactory()
    ai_job = factories.AiFileJobFactory(
        file__creator=user,
        type=job_type,
        status=AiJobStatusChoices.SUCCESS,
        docs_app_id="existing-doc-id",
    )

    client = APIClient()
    client.force_login(user)

    with capture_audit() as events:
        response = client.post(f"/api/v1.0/ai-jobs/{ai_job.id}/open-in-docs/")
    [event] = find_events(events, "file.ai_job.docs_integration.open")
    assert event["event"]["outcome"] == "success"
    assert event["lasuite"]["details"]["ai_job_id"] == str(ai_job.pk)
    assert event["lasuite"]["details"]["job_type"] == job_type
    assert event["entity"]["target"]["id"] == str(ai_job.file_id)

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "doc_url": "https://docs.example.com/docs/existing-doc-id/"
    }


def test_api_ai_jobs_create_in_docs_anonymous_not_allowed():
    """Anonymous users should not be allowed to create Docs documents."""
    ai_job = factories.AiFileJobFactory(status=AiJobStatusChoices.SUCCESS)

    with capture_audit() as events:
        response = APIClient().post(f"/api/v1.0/ai-jobs/{ai_job.id}/create-in-docs/")

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert len(events) == 1
    [request_event] = find_events(
        events, "file.ai_job.transcript.docs_integration.create.request"
    )
    assert request_event["lasuite"]["outcome"] == "denied"
    assert request_event["http"]["response"]["status_code"] == 401


def test_api_ai_jobs_create_in_docs_rejects_unsuccessful_job():
    """Unsuccessful jobs should not create Docs documents."""
    user = factories.UserFactory()
    ai_job = factories.AiFileJobFactory(
        file__creator=user,
        type=AiJobTypeChoices.TRANSCRIPT,
        status=AiJobStatusChoices.PENDING,
    )
    client = APIClient()
    client.force_login(user)

    with (
        patch("core.api.viewsets.create_document_in_docs") as create_document,
        capture_audit() as events,
    ):
        response = client.post(f"/api/v1.0/ai-jobs/{ai_job.id}/create-in-docs/")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json() == {"status": "AI job is not completed yet."}
    create_document.assert_not_called()
    assert len(events) == 1
    [request_event] = find_events(
        events, "file.ai_job.transcript.docs_integration.create.request"
    )
    assert request_event["event"]["outcome"] == "failure"
    assert request_event["http"]["response"]["status_code"] == 400
    assert request_event["lasuite"]["details"]["ai_job_id"] == str(ai_job.pk)


def test_api_ai_jobs_create_in_docs_rejects_existing_document():
    """Jobs already associated with a Docs document should be rejected."""
    user = factories.UserFactory()
    ai_job = factories.AiFileJobFactory(
        file__creator=user,
        type=AiJobTypeChoices.TRANSCRIPT,
        status=AiJobStatusChoices.SUCCESS,
        docs_app_id="existing-doc-id",
    )
    client = APIClient()
    client.force_login(user)

    with patch("core.api.viewsets.create_document_in_docs") as create_document:
        response = client.post(f"/api/v1.0/ai-jobs/{ai_job.id}/create-in-docs/")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json() == {
        "docs_app_id": "AI job is already associated with a document."
    }
    create_document.assert_not_called()


def test_api_ai_jobs_create_in_docs_rejects_existing_creation_claim():
    """A durable creation claim should prevent a concurrent Docs request."""
    user = factories.UserFactory()
    ai_job = factories.AiFileJobFactory(
        file__creator=user,
        type=AiJobTypeChoices.TRANSCRIPT,
        status=AiJobStatusChoices.SUCCESS,
        docs_creation_in_progress=True,
    )
    client = APIClient()
    client.force_login(user)

    with patch(
        "core.api.viewsets.create_document_in_docs",
        side_effect=DocumentCreationAlreadyInProgress,
    ) as create_document:
        response = client.post(f"/api/v1.0/ai-jobs/{ai_job.id}/create-in-docs/")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json() == {
        "docs_app_id": "Document creation is already in progress."
    }
    create_document.assert_called_once_with(ai_job.id)


def test_api_ai_jobs_create_in_docs_resets_claim_when_creation_fails():
    """A confirmed creation failure should release the durable claim."""
    user = factories.UserFactory()
    ai_job = factories.AiFileJobFactory(
        file__creator=user,
        type=AiJobTypeChoices.TRANSCRIPT,
        status=AiJobStatusChoices.SUCCESS,
        docs_app_id=None,
    )
    client = APIClient()
    client.force_login(user)
    client.raise_request_exception = False

    with patch("core.tasks.file.AiFileJob.to_markdown") as to_markdown:
        with patch(
            "core.tasks.file.session.post",
            side_effect=requests.HTTPError("Docs API failed"),
        ):
            to_markdown.return_value = "# Transcript"
            response = client.post(f"/api/v1.0/ai-jobs/{ai_job.id}/create-in-docs/")

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    ai_job.refresh_from_db()
    assert ai_job.docs_creation_in_progress is False


@patch("core.tasks.file.AiFileJob.to_markdown")
@patch("core.tasks.file.session.post")
def test_api_ai_jobs_create_in_docs_creates_document_synchronously(
    post, to_markdown, settings
):
    """A successful transcript should synchronously invoke Docs creation."""
    user = factories.UserFactory()
    ai_job = factories.AiFileJobFactory(
        file__creator=user,
        type=AiJobTypeChoices.TRANSCRIPT,
        status=AiJobStatusChoices.SUCCESS,
        docs_app_id=None,
    )
    client = APIClient()
    client.force_login(user)
    settings.DOCS_BASE_URL = "https://docs.example.com/"
    settings.DOCS_SERVER_TO_SERVER_API_KEY = "docs-api-key"

    to_markdown.return_value = "# Transcript"
    docs_response = Mock()
    docs_response.status_code = 201
    docs_response.headers = {}
    docs_response.iter_content.return_value = [
        json.dumps({"id": "new-doc-id"}).encode()
    ]
    post.return_value = docs_response

    with capture_audit() as events:
        response = client.post(f"/api/v1.0/ai-jobs/{ai_job.id}/create-in-docs/")
    assert len(events) == 2
    [request_event] = find_events(
        events, "file.ai_job.transcript.docs_integration.create.request"
    )
    [event] = find_events(events, "file.ai_job.transcript.docs_integration.create")
    for docs_event in (request_event, event):
        assert docs_event["user"]["target"]["id"] == str(ai_job.file.creator_id)
    assert request_event["event"]["outcome"] == "success"
    assert request_event["http"]["response"]["status_code"] == 201
    assert request_event["http"]["request"]["id"] == event["http"]["request"]["id"]
    assert (
        post.call_args.kwargs["headers"]["X-Request-ID"]
        == event["http"]["request"]["id"]
    )
    assert request_event["lasuite"]["details"]["ai_job_id"] == str(ai_job.pk)
    assert event["event"]["outcome"] == "success"
    assert event["lasuite"]["details"]["ai_job_id"] == str(ai_job.pk)
    assert event["lasuite"]["details"]["docs_id"] == "new-doc-id"

    assert response.status_code == status.HTTP_201_CREATED
    assert response.json() == {"doc_url": "https://docs.example.com/docs/new-doc-id/"}
    post.assert_called_once()
    ai_job.refresh_from_db()
    assert ai_job.docs_app_id == "new-doc-id"
