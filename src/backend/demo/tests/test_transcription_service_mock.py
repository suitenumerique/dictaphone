"""Verify that the fake transcription API uses the direct worker's upload hints."""

from collections.abc import Iterator
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from threading import Thread
from typing import IO
from unittest.mock import patch

import pytest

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
