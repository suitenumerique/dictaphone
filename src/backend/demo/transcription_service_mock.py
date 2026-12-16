"""Development-only transcription endpoint. Run with python -m demo.transcription_service_mock."""

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

WORDS = [
    {"word": "Hello", "start": 0.0, "end": 0.4, "speaker": "SPEAKER_00"},
    {"word": "world.", "start": 0.4, "end": 1.0, "speaker": "SPEAKER_00"},
]
RESPONSE = json.dumps(
    {
        "segments": [
            {
                "start": 0.0,
                "end": 1.0,
                "text": "Hello world.",
                "speaker": "SPEAKER_00",
                "words": WORDS,
            },
        ],
        "word_segments": WORDS,
    }
).encode()


class TranscriptionServiceMockHandler(BaseHTTPRequestHandler):
    """Consume the request body and return a fixed diarized transcript."""

    def do_POST(self):  # pylint: disable=invalid-name
        """Return the fixture for any upload to the transcription endpoint."""
        if self.path != "/v1/audio/transcriptions":
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        remaining = int(self.headers.get("Content-Length", 0))
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 64 * 1024))
            if not chunk:
                return
            remaining -= len(chunk)
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(RESPONSE)))
        self.end_headers()
        self.wfile.write(RESPONSE)


if __name__ == "__main__":
    # Listen on the container network so the worker can reach the mock.
    with ThreadingHTTPServer(("", 8000), TranscriptionServiceMockHandler) as server:
        server.serve_forever()
