"""
Queues used by the dictaphone tasks.
"""

BACKEND_QUEUE = "dictaphone-backend"
TRANSCRIPTION_QUEUE = "dictaphone-transcription"
DIRECT_TRANSCRIPTION_TASK = "core.tasks.direct_transcription.transcribe_direct"
