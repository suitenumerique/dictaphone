"""Catalog of Dictaphone analytics events and their provider wire names."""

from enum import StrEnum


class AnalyticsEvent(StrEnum):
    """Analytics event names."""

    FILE_UPLOADED = "file_uploaded"
    FILE_SOFT_DELETED = "file_soft_deleted"
    FILES_LISTED = "files_listed"
    TRANSCRIPT_GENERATION_SUCCESS = "transcript_generation_success"
    TRANSCRIPT_GENERATION_FAILURE = "transcript_generation_failure"
    TRANSCRIPT_REQUEST = "transcript-request"
    TRANSCRIPT_SUCCESS = "transcript-success"
    TRANSCRIPT_FAILURE = "transcript-failure"
    AUDIO_EXTRACTION_SUCCESS = "audio_extraction_success"
    AUDIO_EXTRACTION_FAILURE = "audio_extraction_failure"
