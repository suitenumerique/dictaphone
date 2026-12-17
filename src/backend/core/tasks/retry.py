"""Shared Celery task retry configuration helpers."""

from django.conf import settings

from requests.exceptions import (
    InvalidHeader,
    InvalidSchema,
    InvalidURL,
    JSONDecodeError,
    MissingSchema,
    RequestException,
    TooManyRedirects,
    URLRequired,
)

from core.utils import redact_url


class RedactedHTTPError(Exception):
    """Keep only safe diagnostics in the exception args for Celery serialization."""

    def __init__(
        self,
        code: str,
        url: str | None = None,
        error_type: str | None = None,
        status: int | None = None,
    ) -> None:
        super().__init__(
            code, redact_url(url) if url is not None else None, error_type, status
        )
        self.code = code
        self.status = status
        self.error_type = error_type

    @property
    def upstream_url(self) -> str | None:
        """Return the redacted endpoint, when the caller knows it."""
        return self.args[1]

    def __str__(self) -> str:
        return f"{self.code} (http_status={self.status}, error_type={self.error_type})"


class RetryableHTTPError(RedactedHTTPError):
    """An HTTP failure eligible for a task retry."""


class DefinitiveHTTPError(RedactedHTTPError):
    """A sanitized HTTP failure that Celery should treat as terminal."""


def is_retryable_http_status(status: int) -> bool:
    """Tell whether a failed response status is eligible for a task retry."""
    return status in settings.HTTP_RETRYABLE_STATUS_LIST


def request_error_status(error: RequestException) -> int | None:
    """Read the status from a response or from a sanitized download error."""
    if error.response is not None:
        return error.response.status_code
    return getattr(error, "http_status", None)


def request_error_class(
    error: RequestException,
) -> type[RetryableHTTPError] | type[DefinitiveHTTPError]:
    """Classify a Requests error using its status or transport failure type."""
    if isinstance(
        error,
        (
            InvalidHeader,
            InvalidSchema,
            InvalidURL,
            JSONDecodeError,
            MissingSchema,
            TooManyRedirects,
            URLRequired,
        ),
    ):
        return DefinitiveHTTPError
    status = request_error_status(error)
    if status is None or is_retryable_http_status(status):
        return RetryableHTTPError
    return DefinitiveHTTPError


def safe_request_error(
    error: RequestException,
    message: str,
    url: str | None,
    *,
    replay_safe: bool = True,
) -> RetryableHTTPError | DefinitiveHTTPError:
    """Keep the supplied endpoint and retry decision without retaining the request."""
    error_class = request_error_class(error) if replay_safe else DefinitiveHTTPError
    return error_class(message, url, type(error).__name__, request_error_status(error))


def build_retry_task_options(*, autoretry_for):
    """Build task decorator kwargs for auto-retry with exponential backoff."""
    return {
        "autoretry_for": autoretry_for,
        "retry_backoff": settings.CELERY_TASK_RETRY_BACKOFF_SECONDS,
        "retry_backoff_max": settings.CELERY_TASK_RETRY_BACKOFF_MAX_SECONDS,
        "retry_jitter": settings.CELERY_TASK_RETRY_JITTER,
        "retry_kwargs": {
            "max_retries": settings.CELERY_TASK_RETRY_MAX_RETRIES,
        },
    }
