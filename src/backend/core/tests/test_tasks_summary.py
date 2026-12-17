"""Tests for summary job orchestration."""

from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError
from celery.exceptions import Retry

from core import factories
from core.models import AiJobStatusChoices, AiJobTypeChoices
from core.tasks.file import handle_transcript_received, submit_summary_job
from core.tasks.retry import RetryableHTTPError

pytestmark = pytest.mark.django_db


@patch("core.tasks.file.send_transcription_ready_email.apply_async")
@patch("core.tasks.file.session.post")
@patch("core.tasks.file.session.get")
def test_task_store_transcript_with_summary_disabled(
    mock_get, mock_post, mock_send_email, settings
):
    """The transcript succeeds without creating a summary job when disabled."""
    settings.AI_SUMMARY_ENABLED = False
    settings.EXTERNAL_SOURCE_ALLOWED_URL_PREFIXES = ["http://example.com/"]
    settings.EXTERNAL_SOURCE_REQUIRE_HTTPS = False
    settings.DATA_POLICY_CONFIGURATIONS = {
        "default": {
            "default": True,
            "auto_create_in_docs": False,
            "send_notification_email": True,
        }
    }
    transcript_job = factories.AiFileJobFactory(
        type=AiJobTypeChoices.TRANSCRIPT, status=AiJobStatusChoices.PENDING
    )
    mock_get.return_value.headers = {}
    mock_get.return_value.iter_content.return_value = [
        b'{"segments": [{"start": 0, "end": 1, "text": "Bonjour", "words": []}],'
        b'"word_segments": []}'
    ]

    handle_transcript_received(
        transcript_job.remote_job_id, "http://example.com/result"
    )

    mock_post.assert_not_called()
    mock_send_email.assert_called_once_with(args=[transcript_job.id])
    transcript_job.refresh_from_db()
    assert transcript_job.status == AiJobStatusChoices.SUCCESS
    assert not transcript_job.file.ai_jobs.filter(
        type=AiJobTypeChoices.SUMMARIZE
    ).exists()


@pytest.mark.parametrize(
    "storage_error,retryable",
    [
        (ReadTimeoutError(endpoint_url="https://private.example"), True),
        (
            ClientError(
                {
                    "ResponseMetadata": {"HTTPStatusCode": 503},
                    "Error": {"Code": "ServiceUnavailable"},
                },
                "GetObject",
            ),
            True,
        ),
        (
            ClientError(
                {
                    "ResponseMetadata": {"HTTPStatusCode": 404},
                    "Error": {"Code": "NoSuchKey"},
                },
                "GetObject",
            ),
            False,
        ),
    ],
)
def test_summary_transcript_storage_retries_only_transient_errors(
    storage_error, retryable
):
    """Transient storage errors spend the retry budget without submitting a summary."""
    transcript = factories.AiFileJobFactory(
        type=AiJobTypeChoices.TRANSCRIPT, status=AiJobStatusChoices.SUCCESS
    )
    summary = factories.AiFileJobFactory(
        file=transcript.file,
        type=AiJobTypeChoices.SUMMARIZE,
        status=AiJobStatusChoices.PENDING,
        remote_job_id=None,
    )
    args = [summary.pk, transcript.pk]
    with (
        patch("core.tasks.file.read_stored_result", side_effect=storage_error),
        patch("core.tasks.file._post_summary_job") as post,
        patch.object(submit_summary_job, "retry", side_effect=Retry()) as retry,
    ):
        if retryable:
            with pytest.raises(Retry):
                submit_summary_job(*args)
            error = retry.call_args.kwargs["exc"]
            assert isinstance(error, RetryableHTTPError)
            assert "private.example" not in repr(error)
            summary.refresh_from_db()
            assert summary.status == AiJobStatusChoices.PENDING
        else:
            with pytest.raises(RuntimeError, match="Creating summary job failed"):
                submit_summary_job(*args)
            retry.assert_not_called()
        post.assert_not_called()

    if retryable:
        with (
            patch("core.tasks.file.read_stored_result", side_effect=storage_error),
            pytest.raises(RetryableHTTPError, match="Summary transcript read failed"),
        ):
            submit_summary_job.apply(
                args=args,
                retries=submit_summary_job.retry_kwargs["max_retries"],
                throw=True,
            )
    summary.refresh_from_db()
    assert summary.status == AiJobStatusChoices.FAILED
