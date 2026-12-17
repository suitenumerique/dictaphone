"""Development-only transcription endpoint. Run with python -m demo.transcription_service_mock."""

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from math import ceil, isfinite

from django.conf import settings
from django.core.exceptions import SuspiciousOperation
from django.core.handlers.wsgi import LimitedStream
from django.http.multipartparser import MultiPartParser, MultiPartParserError

TURNS = (
    "Let's start by reviewing what we agreed last time.",
    "I've shared the notes with everyone on the team.",
    "We should decide who will handle the next steps.",
    "I'll update the schedule after we finish this discussion.",
)
MAX_SEGMENTS = 4_000


def _transcript(speaker_count: int, duration: float) -> bytes:
    """Generate a bounded transcript spanning the recording with rotating speakers."""
    # Aim for one turn every four seconds and give each supported speaker a turn.
    segment_count = min(MAX_SEGMENTS, max(speaker_count, ceil(duration / 4)))
    segment_duration = duration / segment_count
    segments = []
    word_segments = []
    for index in range(segment_count):
        start = index * segment_duration
        end = duration if index == segment_count - 1 else (index + 1) * segment_duration
        speaker = f"SPEAKER_{index % speaker_count:02}"
        text = TURNS[index % len(TURNS)]
        tokens = text.split()
        words = [
            {
                "word": token,
                "start": start + (end - start) * (position / len(tokens)),
                "end": start + (end - start) * ((position + 1) / len(tokens)),
                "speaker": speaker,
            }
            for position, token in enumerate(tokens)
        ]
        segments.append(
            {
                "start": start,
                "end": end,
                "text": text,
                "speaker": speaker,
                "words": words,
            }
        )
        word_segments.extend(words)
    return json.dumps({"segments": segments, "word_segments": word_segments}).encode()


class TranscriptionServiceMockHandler(BaseHTTPRequestHandler):
    """Return a synthetic diarized transcript for a multipart audio upload."""

    def do_POST(self) -> None:  # pylint: disable=invalid-name
        """Use optional speaker and duration hints, defaulting to one speaker and one second."""
        if self.path != "/v1/audio/transcriptions":
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            # With no upload handlers Django drains file parts without storing them.
            fields, _ = MultiPartParser(
                {
                    "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                    "CONTENT_LENGTH": length,
                },
                LimitedStream(self.rfile, length),
                [],
            ).parse()
            speaker_count = int(fields.get("diarization_num_speakers", "1"))
            duration = float(fields.get("audio_duration_seconds", "1"))
            if speaker_count < 1 or not isfinite(duration) or duration < 0:
                raise ValueError
        except MultiPartParserError, SuspiciousOperation, ValueError:
            self.send_error(HTTPStatus.BAD_REQUEST)
            return

        self.log_message("transcription_prompt=%s", fields.get("transcription_prompt"))
        response = (
            _transcript(min(speaker_count, MAX_SEGMENTS), duration)
            if duration > 0
            else b'{"segments": [], "word_segments": []}'
        )
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)


if __name__ == "__main__":
    settings.configure()
    # Listen on the container network so the worker can reach the mock.
    with ThreadingHTTPServer(("", 8000), TranscriptionServiceMockHandler) as server:
        server.serve_forever()
