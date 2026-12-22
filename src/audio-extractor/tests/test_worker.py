"""Task processing and polling tests."""

import logging
import threading
import time
from os import environ
from subprocess import TimeoutExpired
from unittest.mock import Mock, patch

import pytest
import requests
from lasuite.future.logging.audit.testing import capture_audit, find_events

from audio_extractor.api_models import (
    TranscodingCompletion,
    ValidationCompletion,
    ValidationJob,
)
from audio_extractor.auditing import configure_audit_logging, log_audio_job
from audio_extractor.health import HealthState
from audio_extractor.http_client import configure_session
from audio_extractor.supervisor import _process_attempt
from audio_extractor.utils import ProcessingError
from audio_extractor.worker import (
    _log_job_failure,
    _post_completion,
    process_transcoding_job,
    process_validation_job,
    run,
)


@pytest.mark.parametrize("personal_data", [None, "true"])
def test_audio_audit_personal_data_is_opt_in(
    monkeypatch, validation_task, personal_data
):
    """Keep account identifiers in audio audit logs and gate email and name."""
    setting = "AUDIT_LOG_PERSONAL_DATA"
    monkeypatch.delenv(setting, raising=False)
    if personal_data:
        monkeypatch.setenv(setting, personal_data)
    monkeypatch.setenv("AUDIT_LOG_SERVICE_NAME", "test-audio-extractor")
    validation_task.audit_context.actor.update(
        email="creator@example.com", full_name="Test Creator", sub="creator-sub"
    )
    with patch.dict(environ):
        environ.pop("AUDIT_LOG_SERVICE_NODE_ROLES", None)
        with patch(
            "audio_extractor.auditing.logging.getLogger",
            return_value=logging.Logger("test-audio-audit"),
        ):
            configure_audit_logging()

        with capture_audit() as audit_events:
            log_audio_job(validation_task)

    [event] = find_events(audit_events, "file.validate")
    assert event["service"]["node"]["roles"] == ["worker"]
    assert event["user"]["id"] == "creator-123"
    assert event["user"]["target"]["id"] == "creator-123"
    assert event["lasuite"]["user_target"]["sub"] == "creator-sub"
    if personal_data:
        assert event["user"]["email"] == "creator@example.com"
        assert event["user"]["full_name"] == "Test Creator"
        assert event["user"]["target"]["email"] == "creator@example.com"
    else:
        assert "email" not in event["user"]
        assert "full_name" not in event["user"]
        assert "email" not in event["user"]["target"]


@pytest.mark.parametrize("mode", ["transcoding", "validation"])
@pytest.mark.parametrize(
    "body",
    [
        '{"detail":"Attempt has expired."}',
        "Upstream unavailable",
        "",
        "Rejected https://storage.test/audio?signature=secret",
    ],
)
def test_completion_rejection_includes_response_in_logs_and_exception(
    config, http_session, caplog, mode, body
):
    config = config.model_copy(update={"mode": mode})
    completion = (
        TranscodingCompletion if mode == "transcoding" else ValidationCompletion
    )
    payload = completion(id="job-123", status="failure", error="bad media")
    response = requests.Response()
    response.status_code = 409
    response.url = (
        f"https://user:password@api.example.test/audio-jobs/{mode}/complete"
        "?token=secret#private"
    )
    response._content = body.encode()

    with (
        patch.object(http_session, "post", return_value=response) as post,
        pytest.raises(requests.HTTPError) as error,
    ):
        _post_completion(config, f"audio-jobs/{mode}/complete", payload)

    post.assert_called_once()
    assert error.value.response is response
    for message in (str(error.value), caplog.text):
        assert "409" in message
        assert f"{mode} job job-123" in message
        assert "reported_status=failure" in message
        assert "response=" in message
        assert "signature=secret" not in message
        assert "user:password" not in message
        assert "token=secret" not in message
        assert "#private" not in message
        if "?" not in body:
            assert body in message
        else:
            assert "https://storage.test/audio?[redacted]" in message


@pytest.mark.parametrize(
    "body",
    ["Upstream unavailable", "Rejected https://user:pass@[invalid?token=secret"],
)
def test_completion_server_error_still_retries(config, http_session, caplog, body):
    response = requests.Response()
    response.status_code = 503
    response.url = f"{config.api_url}/audio-jobs/transcoding/complete"
    response._content = body.encode()
    payload = TranscodingCompletion(id="job-123", status="failure", error="bad media")
    with (
        patch.object(http_session, "post", side_effect=[response, Mock()]) as post,
        patch("audio_extractor.utils.time.sleep"),
    ):
        _post_completion(config, "audio-jobs/transcoding/complete", payload)

    assert post.call_count == 2
    assert "user:pass" not in caplog.text
    assert "token=secret" not in caplog.text
    if "https://" in body:
        assert "response=Rejected [redacted]" in caplog.text


@pytest.mark.parametrize("mode", ["transcoding", "validation"])
@pytest.mark.parametrize("status", ["success", "failure"])
def test_gone_completion_finishes_without_errors_or_retries(  # noqa: PLR0913
    config, task, http_session, caplog, mode, status
):
    config = config.model_copy(update={"mode": mode})
    if mode == "validation":
        task = ValidationJob(
            job_kind="validation",
            id=task.id,
            source_url=task.source_url,
            expires_at=task.expires_at,
        )
    process = (
        process_transcoding_job if mode == "transcoding" else process_validation_job
    )

    def download(_url, destination, *_args, **_kwargs):
        destination.write_bytes(b"source")

    def convert(_source, output, *_args, **_kwargs):
        output.write_bytes(b"converted")
        return 12.5

    def run_child(child_config, job, *_args, **_kwargs):
        # Exercise the real worker inline instead of spawning a subprocess.
        assert process(child_config, job) is None
        return True

    response = requests.Response()
    response.status_code = 410
    response._content = (
        b'{"detail":"File is no longer available for audio processing."}'
    )
    with (
        caplog.at_level("INFO"),
        patch("audio_extractor.worker._download", side_effect=download),
        patch(
            "audio_extractor.worker._convert",
            side_effect=ProcessingError("bad media")
            if status == "failure"
            else convert,
        ),
        patch(
            "audio_extractor.worker._validate_opus",
            side_effect=ProcessingError("bad media") if status == "failure" else None,
        ),
        patch("audio_extractor.worker._upload"),
        patch.object(http_session, "post", return_value=response) as post,
        patch("audio_extractor.utils.time.sleep") as sleep,
        patch("audio_extractor.supervisor._run_child", side_effect=run_child) as child,
    ):
        _process_attempt(
            config, task, time.monotonic(), threading.Event(), HealthState(10)
        )

    child.assert_called_once()
    assert child.call_args.kwargs == {}
    post.assert_called_once()
    assert post.call_args.args[0] == f"{config.api_url}/audio-jobs/{mode}/complete"
    payload = post.call_args.kwargs["json"]
    assert payload["id"] == task.id
    assert payload["status"] == status
    if status == "failure":
        assert payload["error"] == "bad media"
    sleep.assert_not_called()
    assert f"{mode} job job-123 is no longer available" in caplog.text
    assert f"{mode} job job-123 processing completed" in caplog.text
    # Failed media processing is logged, but the 410 itself adds no errors.
    errors = [
        record
        for record in caplog.records
        if record.name == "audio_extractor.worker" and record.levelno >= 30
    ]
    assert len(errors) == (1 if status == "failure" else 0)
    if errors:
        assert "failed (ProcessingError: bad media)" in errors[0].getMessage()


def test_transcoding_success_uploads_and_reports_duration(config, task, http_session):
    response = Mock()

    def download(_url, destination, *_args, **_kwargs):
        destination.write_bytes(b"source")

    def convert(_source, output, *_args, **_kwargs):
        output.write_bytes(b"converted")
        return 12.5

    with (
        patch(
            "audio_extractor.worker._download", side_effect=download
        ) as download_mock,
        patch("audio_extractor.worker._convert", side_effect=convert) as convert_mock,
        patch("audio_extractor.worker._upload") as upload,
        patch.object(http_session, "post", return_value=response) as post,
        capture_audit() as audit_events,
    ):
        process_transcoding_job(config, task)

    [event] = find_events(audit_events, "file.transcode")
    assert event["event"]["outcome"] == "success"
    assert event["lasuite"]["details"]["audio_job_id"] == task.id
    download_id = download_mock.call_args.kwargs["request_id"]
    upload_id = upload.call_args.kwargs["request_id"]
    assert download_id != upload_id
    assert event["http"]["request"]["id"] == download_id
    assert event["lasuite"]["details"]["upload_request_id"] == upload_id
    download_mock.assert_called_once()
    convert_mock.assert_called_once()
    upload.assert_called_once()
    assert upload.call_args.args[0] == task.destination_url
    assert upload.call_args.kwargs["destination_headers"] == {}
    post.assert_called_once()
    assert post.call_args.args[0] == (
        "https://api.example.test/api/internal/v1.0/audio-jobs/transcoding/complete"
    )
    payload = post.call_args.kwargs["json"]
    assert payload["id"] == "job-123"
    assert payload["status"] == "success"
    assert payload["duration_seconds"] == 12.5
    metrics = payload["metadata"]
    assert metrics["download_file_size_bytes"] == 6
    assert metrics["result_file_size_bytes"] == 9
    assert metrics["download_seconds"] >= 0
    assert metrics["convert_seconds"] >= 0
    assert metrics["upload_seconds"] >= 0
    assert post.call_args.kwargs["headers"] == {
        "Authorization": "Bearer worker-token-for-tests-0123456789"
    }
    assert http_session.headers["User-Agent"] == config.user_agent
    assert post.call_args.kwargs["timeout"] == 30
    response.raise_for_status.assert_called_once()


def test_transcoding_worker_passes_job_acl_to_upload(config, task, http_session):
    task = task.model_copy(
        update={
            "destination_headers": {
                "X-amz-acl": "private",
                "x-amz-server-side-encryption": "AES256",
            }
        }
    )

    def download(_url, destination, *_args, **_kwargs):
        destination.write_bytes(b"source")

    def convert(_source, output, *_args, **_kwargs):
        output.write_bytes(b"converted")
        return 12.5

    with (
        patch("audio_extractor.worker._download", side_effect=download),
        patch("audio_extractor.worker._convert", side_effect=convert),
        patch("audio_extractor.worker._upload") as upload,
        patch.object(http_session, "post"),
    ):
        process_transcoding_job(config, task)

    assert upload.call_args.kwargs["destination_headers"] == {
        "X-amz-acl": "private",
        "x-amz-server-side-encryption": "AES256",
    }


@pytest.mark.parametrize(
    ("error", "audit_error"),
    [
        (None, None),
        (
            ProcessingError("invalid Opus: /audio?signature=unchanged"),
            "ProcessingError",
        ),
        (TimeoutExpired("opusinfo", 5), "timeout"),
    ],
)
def test_validation_mode_validates_without_upload_or_duration(
    config, validation_task, http_session, error, audit_error
):
    config = config.model_copy(update={"mode": "validation"})
    response = Mock()
    http_session = configure_session(config)

    def download(_url, destination, *_args, **_kwargs):
        destination.write_bytes(b"source")

    with (
        patch("audio_extractor.worker._download", side_effect=download),
        patch("audio_extractor.worker._validate_opus", side_effect=error) as validate,
        patch("audio_extractor.worker._upload") as upload,
        patch.object(http_session, "post", return_value=response) as post,
        capture_audit() as audit_events,
    ):
        process_validation_job(config, validation_task)

    [event] = find_events(audit_events, "file.validate")
    outcome = "failure" if error else "success"
    assert event["event"]["outcome"] == outcome
    assert event["user"]["id"] == "creator-123"
    assert event["entity"]["target"]["id"] == "file-123"
    assert event["lasuite"]["details"]["audio_job_id"] == validation_task.id
    if error:
        assert event["error"]["message"] == audit_error
        assert event["lasuite"]["details"]["stage"] == "validate"
    assert "signature=unchanged" not in str(event)
    validate.assert_called_once()
    upload.assert_not_called()
    assert post.call_args.args[0] == (
        "https://api.example.test/api/internal/v1.0/audio-jobs/validation/complete"
    )
    payload = post.call_args.kwargs["json"]
    assert payload["id"] == "job-123"
    assert payload["status"] == outcome
    assert "duration_seconds" not in payload
    assert payload["metadata"]["download_file_size_bytes"] == 6
    assert payload["metadata"]["download_seconds"] >= 0
    assert payload["metadata"]["validate_seconds"] >= 0
    assert post.call_args.kwargs["headers"] == {
        "Authorization": "Bearer worker-token-for-tests-0123456789"
    }
    assert (
        http_session.headers["User-Agent"]
        == config.model_copy(update={"mode": "validation"}).user_agent
    )


@pytest.mark.parametrize(
    ("error", "audit_error"),
    [
        (ProcessingError("bad media"), "ProcessingError"),
        (TimeoutExpired("ffmpeg", 5), "timeout"),
    ],
)
def test_processing_error_is_reported_and_logged_without_signed_urls(  # noqa: PLR0913
    config, task, caplog, http_session, error, audit_error
):
    with (
        patch("audio_extractor.worker._download", side_effect=error),
        patch.object(http_session, "post") as post,
        capture_audit() as audit_events,
    ):
        process_transcoding_job(config, task)

    [event] = find_events(audit_events, "file.transcode")
    assert event["event"]["outcome"] == "failure"
    assert event["error"]["message"] == audit_error
    assert "signature=unchanged" not in str(event)
    assert post.call_args.args[0] == (
        "https://api.example.test/api/internal/v1.0/audio-jobs/transcoding/complete"
    )
    payload = post.call_args.kwargs["json"]
    assert payload["id"] == "job-123"
    assert payload["status"] == "failure"
    assert payload["error"] == str(error)
    assert payload["metadata"]["download_seconds"] >= 0
    assert f"{task.source_url.split('?', maxsplit=1)[0]}?[redacted]" in caplog.text
    assert f"{task.destination_url.split('?', maxsplit=1)[0]}?[redacted]" in caplog.text
    assert "signature=unchanged" not in caplog.text


def test_exception_urls_are_redacted_in_logs(task, caplog):
    _log_job_failure(
        "Transcoding",
        task.id,
        task.source_url,
        RuntimeError(f"download failed for {task.source_url}"),
        task.destination_url,
    )

    assert f"{task.source_url.split('?', maxsplit=1)[0]}?[redacted]" in caplog.text
    assert "signature=unchanged" not in caplog.text


@pytest.mark.parametrize(
    "url",
    [
        "/audio/file?signature=unchanged",
        "/other/file?token=secret",
        "https://other.test/file?token=secret",
    ],
)
def test_exception_queries_leave_redaction_marker(task, caplog, url):
    _log_job_failure(
        "Transcoding", task.id, task.source_url, RuntimeError(f"failed: {url}")
    )

    assert f"failed: {url.split('?', maxsplit=1)[0]}?[redacted]" in caplog.text
    assert "signature=unchanged" not in caplog.text
    assert "token=secret" not in caplog.text


def test_source_download_failure_is_reported_to_callback(config, task, http_session):
    """A storage transfer outage is reported as a failed task."""
    with (
        patch(
            "audio_extractor.worker._download",
            side_effect=requests.ConnectionError("temporary storage outage"),
        ),
        patch.object(http_session, "post") as post,
    ):
        process_transcoding_job(config, task)

    payload = post.call_args.kwargs["json"]
    assert payload["id"] == "job-123"
    assert payload["status"] == "failure"
    assert payload["error"] == "temporary storage outage"
    assert payload["metadata"]["download_seconds"] >= 0


def test_run_cleans_work_directory_and_sends_worker_bearer(lifecycle, tmp_path):
    config, _, _ = lifecycle
    stale_file = config.work_dir / "stale"
    stale_file.write_text("old task")
    external_directory = tmp_path.parent / "external"
    external_directory.mkdir()
    outside_file = external_directory / "outside"
    outside_file.write_text("keep")
    stale_link = config.work_dir / "link"
    stale_link.symlink_to(external_directory, target_is_directory=True)
    response = Mock(status_code=204)
    with patch("requests.Session.get", return_value=response) as get:
        run(config)

    assert not stale_file.exists()
    assert not stale_link.exists()
    assert outside_file.read_text() == "keep"
    get.assert_called_once_with(
        "https://api.example.test/api/internal/v1.0/audio-jobs/transcoding/next",
        headers={
            "Authorization": "Bearer worker-token-for-tests-0123456789",
        },
        timeout=30,
    )


def test_validation_worker_polls_validation_route(lifecycle):
    config, _, _ = lifecycle
    config = config.model_copy(update={"mode": "validation"})
    response = Mock(status_code=204)
    with patch("requests.Session.get", return_value=response) as get:
        run(config)

    assert (
        get.call_args.args[0]
        == "https://api.example.test/api/internal/v1.0/audio-jobs/validation/next"
    )
    assert get.call_args.kwargs["headers"] == {
        "Authorization": "Bearer worker-token-for-tests-0123456789"
    }


def test_run_processes_a_returned_task(lifecycle, task):
    config, _, _ = lifecycle
    response = Mock(status_code=200)
    response.json.return_value = task.model_dump()
    with (
        patch("requests.Session.get", return_value=response),
        patch("audio_extractor.supervisor._process_attempt") as process,
    ):
        process.side_effect = lambda *_args: lifecycle[2].set()
        run(config)

    assert process.call_count == 1
    assert process.call_args.args[:2] == (config, task)
