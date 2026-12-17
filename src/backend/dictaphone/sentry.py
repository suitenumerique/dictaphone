"""Keep diagnostic endpoints and remove sensitive HTTP and task data from Sentry."""

import re
from typing import cast
from urllib.parse import unquote

from sentry_sdk.types import Event, Hint

_URL = re.compile(r"(?i)\bhttps?(?::|%(?:25)*3a)(?:(?:\\?/)|%(?:25)*2f){2}[^\s<>\"\']+")
_SENSITIVE_HTTP_FIELDS = frozenset(
    {
        "http.query",
        "http.fragment",
        "url.query",
        "url.fragment",
        "query_string",
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
    }
)


def scrub_urls(value, _hint=None):
    """Remove URL queries, fragments and user credentials from nested data."""
    if isinstance(value, str):
        # Import lazily: Sentry is configured while Django settings are loading.
        # pylint: disable-next=import-outside-toplevel
        from core.utils import redact_url  # noqa: PLC0415

        def redact(match):
            candidate = match.group().replace("\\/", "/")
            for _ in range(3):
                decoded = unquote(candidate)
                if decoded == candidate:
                    break
                candidate = decoded
            # Fail closed if additional encoding remains after the decoding limit.
            if re.search(r"%[0-9a-f]{2}", candidate, re.IGNORECASE):
                return "[redacted URL]"
            return redact_url(candidate)

        return _URL.sub(redact, value)
    if isinstance(value, dict):
        return {
            scrub_urls(key): scrub_urls(item)
            for key, item in value.items()
            if not isinstance(key, str) or key.lower() not in _SENSITIVE_HTTP_FIELDS
        }
    if isinstance(value, (list, tuple)):
        return [scrub_urls(item) for item in value]
    return value


def before_send(event: Event, hint: Hint | None) -> Event:
    """Attach the redacted endpoint and remove request bodies and task arguments."""
    exc_info = (hint or {}).get("exc_info")
    if exc_info:
        # Django imports this module while settings are still loading.
        # pylint: disable-next=import-outside-toplevel
        from core.tasks.retry import RedactedHTTPError  # noqa: PLC0415

        error = exc_info[1]
        if isinstance(error, RedactedHTTPError) and error.upstream_url is not None:
            event.setdefault("extra", {})["upstream_url"] = error.upstream_url
    request = event.get("request") or {}
    request.pop("data", None)
    request.pop("cookies", None)
    task = cast(dict[str, object] | None, (event.get("extra") or {}).get("celery-job"))
    task = task or {}
    task.pop("args", None)
    task.pop("kwargs", None)
    return scrub_urls(event)
