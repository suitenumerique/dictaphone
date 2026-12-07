"""Tests for Docs tasks that respect per-tenant settings."""

from unittest.mock import patch

import pytest

from core import factories
from core.models import AiJobStatusChoices, AiJobTypeChoices
from core.tasks.file import create_document_in_docs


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
