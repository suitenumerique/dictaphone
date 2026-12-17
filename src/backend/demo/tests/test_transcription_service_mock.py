"""Verify that the fake transcription API uses the direct worker's upload hints."""

from collections.abc import Iterator
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from threading import Thread
from typing import IO
from unittest.mock import patch

import pytest
import requests
from requests_toolbelt import MultipartDecoder

from core.models import AiFileJob, AudioJob, File, ObjectStorageObject
from core.tasks import transcription_service

from demo.transcription_service_mock import TranscriptionServiceMockHandler


@contextmanager
def mock_endpoint() -> Iterator[str]:
    """Run the fake endpoint on an available port for the duration of a test."""
    with ThreadingHTTPServer(
        ("127.0.0.1", 0), TranscriptionServiceMockHandler
    ) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1"
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize(
    ("prompt", "logged_prompt"),
    [
        (None, "None"),
        ("Use the glossary.\nKeep acronyms.", r"Use the glossary.\x0aKeep acronyms."),
    ],
)
def test_mock_logs_transcription_prompt(
    capsys, prompt: str | None, logged_prompt: str
) -> None:
    """Log the received prompt on one line, including when it was omitted."""
    data = {"transcription_prompt": prompt} if prompt is not None else {}
    with mock_endpoint() as url:
        response = requests.post(
            f"{url}/audio/transcriptions",
            data=data,
            files={"file": ("audio.ogg", b"audio", "audio/ogg")},
            timeout=5,
        )

    assert response.status_code == 200
    assert f"transcription_prompt={logged_prompt}\n" in capsys.readouterr().err


@pytest.mark.parametrize("language", ["fr", ""])
def test_transcription_multipart_payload(settings, language: str) -> None:
    """Verify configured fields and request-owned fields on the wire."""
    settings.TRANSCRIPTION_SERVICE_BASE_URL = "https://transcription.example/v1"
    settings.TRANSCRIPTION_SERVICE_PAYLOAD = {
        "model": "custom-model",
        "response_format": "custom-json",
        "temperature": "0.1",
        "transcription_language": "en",
        "transcription_word_timestamps": "false",
        "diarization_num_speakers": "7",
        "audio_duration_seconds": "99",
        "file": "replacement",
    }
    job = AiFileJob(
        file=File(duration_seconds=1.5),
        language=language,
        participant_count=2 if language else None,
        validated_audio_job=AudioJob(
            source_job=AudioJob(output_object=ObjectStorageObject())
        ),
    )

    def stage_audio(_source: ObjectStorageObject, stream: IO[bytes]) -> None:
        stream.write(b"audio bytes")
        stream.seek(0)

    with (
        patch.object(transcription_service, "_download_audio", side_effect=stage_audio),
        patch.object(transcription_service, "log_service_call"),
        patch.object(transcription_service.requests, "post") as post,
    ):
        response = post.return_value.__enter__.return_value
        response.status_code = 200
        response.headers = {}
        response.iter_content.return_value = [b'{"segments": []}']
        # Decode while the staged audio is still open.
        parts = []

        def capture_request(_url, *, data, headers, **_kwargs):
            parts.extend(
                MultipartDecoder(data.to_string(), headers["Content-Type"]).parts
            )
            return post.return_value

        post.side_effect = capture_request
        transcription_service.transcribe(job)

    fields = {
        part.headers[b"Content-Disposition"].split(b'"')[1].decode(): part.content
        for part in parts
    }
    expected = {
        "model": b"custom-model",
        "response_format": b"custom-json",
        "temperature": b"0.1",
        "transcription_prompt": settings.TRANSCRIPTION_SERVICE_PROMPT_PREFIX.encode(),
        "transcription_word_timestamps": b"true",
        "audio_duration_seconds": b"1.5",
        "file": b"audio bytes",
    }
    if language:
        expected.update(transcription_language=b"fr", diarization_num_speakers=b"2")
    assert fields == expected
    assert len(parts) == len(expected)


@pytest.mark.parametrize(
    ("participant_count", "duration", "expected_speakers", "expected_segments"),
    [(None, 0.8, 1, 1), (3, 17.5, 3, 5), (3, 0.7, 3, 3)],
)
def test_mock_transcription_uses_job_hints(
    settings,
    participant_count: int | None,
    duration: float,
    expected_speakers: int,
    expected_segments: int,
) -> None:
    """Exercise the real multipart transport and the fake endpoint together."""
    job = AiFileJob(
        file=File(duration_seconds=duration, participant_count=2),
        participant_count=participant_count,
        validated_audio_job=AudioJob(
            source_job=AudioJob(output_object=ObjectStorageObject())
        ),
    )

    def stage_audio(_source: ObjectStorageObject, stream: IO[bytes]) -> None:
        stream.write(b"audio" * 20_000)
        stream.seek(0)

    with (
        mock_endpoint() as url,
        patch.object(transcription_service, "_download_audio", side_effect=stage_audio),
        patch.object(transcription_service, "log_service_call"),
    ):
        settings.TRANSCRIPTION_SERVICE_BASE_URL = url
        transcript, _, _ = transcription_service.transcribe(job)

    segments = transcript.segments
    assert len(segments) == expected_segments
    assert {segment.speaker for segment in segments} == {
        f"SPEAKER_{index:02}" for index in range(expected_speakers)
    }
    assert segments[0].start == 0
    assert segments[-1].end == duration
    assert transcript.word_segments == tuple(
        word for segment in segments for word in segment.words
    )
    for segment in segments:
        assert all(
            segment.start <= word.start <= word.end <= segment.end
            and word.speaker == segment.speaker
            for word in segment.words
        )
