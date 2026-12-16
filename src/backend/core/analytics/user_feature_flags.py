"""Catalog of feature flags used by Dictaphone."""

from enum import StrEnum


class UserFeatureFlag(StrEnum):
    """Feature flags and their provider keys."""

    RECORDING_PARTICIPANT_COUNT_ENABLED = "recording-participant-count-enabled"
    EXPERIMENTAL_DIRECT_TRANSCRIPTION = "experimental-direct-transcription"
