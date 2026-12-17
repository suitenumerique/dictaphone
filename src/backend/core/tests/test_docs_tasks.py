"""Tests for Docs tasks that respect per-tenant settings."""

from io import BytesIO
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
import requests

from core import factories
from core.models import AiJobStatusChoices, AiJobTypeChoices
from core.tasks.file import create_document_in_docs
from core.tasks.retry import DefinitiveHTTPError


@pytest.mark.django_db
@patch("core.tasks.file.session.post")
def test_task_create_document_in_docs_skips_missing_job(mock_post):
    """A queued task may outlive its transcript."""
    create_document_in_docs(uuid4())

    mock_post.assert_not_called()


@pytest.mark.django_db
@patch("core.tasks.file.session.post")
def test_task_create_document_in_docs_skips_disabled_profile(mock_post, settings):
    """Already-queued jobs respect the Docs switch when the worker receives them."""
    settings.DATA_POLICY_CONFIGURATIONS = {
        "default": {"default": True, "docs_integration_enabled": False}
    }
    job = factories.AiFileJobFactory(
        type=AiJobTypeChoices.TRANSCRIPT, status=AiJobStatusChoices.SUCCESS
    )

    create_document_in_docs(job.id)

    mock_post.assert_not_called()
    job.refresh_from_db()
    assert job.docs_app_id is None
    assert not job.docs_creation_in_progress


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("failure", "retry"),
    [
        (requests.ConnectTimeout, True),
        (429, True),
        (requests.ConnectionError, False),
        (503, False),
    ],
)
def test_task_create_document_in_docs_retries_only_replay_safe_failures(failure, retry):
    """Retry safe failures after releasing the claim and persist an acknowledged ID."""
    job = factories.AiFileJobFactory(
        type=AiJobTypeChoices.TRANSCRIPT, status=AiJobStatusChoices.SUCCESS
    )
    if isinstance(failure, int):
        first_attempt = requests.Response()
        first_attempt.status_code = failure
        first_attempt.raw = BytesIO()
    else:
        first_attempt = failure("connection failed")
    success = Mock(status_code=201, headers={})
    success.iter_content.return_value = [b'{"id":"new-document"}']

    with (
        patch.object(type(job), "to_markdown", return_value="# Transcript"),
        patch(
            "core.tasks.file.session.post", side_effect=[first_attempt, success]
        ) as post,
    ):
        result = create_document_in_docs.apply(args=[job.pk], throw=False)

    job.refresh_from_db()
    assert not job.docs_creation_in_progress
    if retry:
        assert result.successful()
        assert post.call_count == 2
        assert job.docs_app_id == "new-document"
    else:
        assert isinstance(result.result, DefinitiveHTTPError)
        post.assert_called_once()
        assert job.docs_app_id is None
