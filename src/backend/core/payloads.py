"""Shared bounds for untrusted AI payloads, including stored legacy results."""

from collections.abc import Callable
from contextlib import closing
from enum import Enum
from typing import Literal, cast, overload

from django.conf import settings

from requests import RequestException, Response

from core.storage import get_storage_bucket_name
from core.tasks.retry import safe_request_error

CHUNK_SIZE = 64 * 1024


class _DownloadMode(Enum):
    OPEN_RESPONSE = "open_response"


class PayloadLimitExceeded(ValueError):
    """A permanent payload rejection, deliberately outside HTTP retry errors."""


def result_limit(job_type):
    """Use the same limits when receiving, serving, and exporting results."""
    if job_type == "transcript":
        return settings.PAYLOAD_TRANSCRIPT_MAX_BYTES
    if job_type == "summary":
        return settings.PAYLOAD_SUMMARY_MAX_BYTES
    raise ValueError("Unknown AI result type")


def check_content_length(value, limit):
    """Reject an oversized advertised length; actual bytes are always counted too."""
    try:
        length = int(value)
    except TypeError, ValueError:
        return
    if length > limit:
        raise PayloadLimitExceeded("Payload exceeds byte limit")


def bounded_chunks(chunks, limit):
    """Collect at most limit bytes, without retaining an oversized chunk."""
    content = bytearray()
    for chunk in chunks:
        if len(content) + len(chunk) > limit:
            raise PayloadLimitExceeded("Payload exceeds byte limit")
        content.extend(chunk)
    return bytes(content)


def read_stream(stream, limit):
    """Never issue an unbounded read, even if size metadata is absent or false."""
    return bounded_chunks(
        iter(lambda: stream.read(min(CHUNK_SIZE, limit + 1)), b""), limit
    )


@overload
def read_response(
    response: Response, limit: int, *, check_status: bool = False
) -> bytes: ...


@overload
def read_response(
    response: Callable[[], Response],
    limit: int,
    *,
    check_status: bool = False,
    download_url: str | None,
) -> bytes: ...


def read_response(
    response: Response | Callable[[], Response],
    limit: int,
    *,
    check_status: bool = False,
    download_url: str | None | Literal[_DownloadMode.OPEN_RESPONSE] = (
        _DownloadMode.OPEN_RESPONSE
    ),
) -> bytes:
    """Read bounded, decompressed bytes and close the response.

    With ``download_url``, pass a zero-argument fetch function so request failures
    during both fetching and streaming are classified and redacted. An open
    response preserves Requests errors for callers with their own retry policy.
    Pass ``download_url=None`` to classify fetch errors without recording a URL.
    """
    try:
        if download_url is _DownloadMode.OPEN_RESPONSE:
            opened_response = cast(Response, response)
        else:
            opened_response = cast(Callable[[], Response], response)()
        with closing(opened_response):
            if check_status:
                opened_response.raise_for_status()
            check_content_length(opened_response.headers.get("Content-Length"), limit)
            return bounded_chunks(
                opened_response.iter_content(chunk_size=min(CHUNK_SIZE, limit + 1)),
                limit,
            )
    except RequestException as exc:
        if download_url is _DownloadMode.OPEN_RESPONSE:
            raise
        raise safe_request_error(
            exc, "External result download failed", download_url
        ) from None


def read_stored_result(storage, key, job_type):
    """Read S3 directly: storage.open can spool the entire object before read(n)."""
    limit = result_limit(job_type)
    result = storage.connection.meta.client.get_object(
        Bucket=get_storage_bucket_name(storage), Key=key
    )
    with closing(result["Body"]) as body:
        check_content_length(result.get("ContentLength"), limit)
        content = read_stream(body, limit)
    return content
