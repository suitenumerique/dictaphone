"""Clear the configured analytics cache namespace through the management CLI."""

from io import StringIO
from uuid import uuid4

from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError

import pytest
from lasuite.future.logging.audit.testing import capture_audit, find_events


def test_clear_analytics_cache(settings):
    """Clear all matching user entries and treat glob characters literally."""
    namespace = f"test:{uuid4()}:"
    prefix = f"{namespace}flags[*]\\?:"
    settings.ANALYTICS_BACKEND_SETTINGS = {"feature_flags_cache_prefix": prefix}
    flag_keys = [f"{prefix}{uuid4()}" for _ in range(2)]
    retained_keys = [
        f"{namespace}flags*\\x:{uuid4()}",
        f"{prefix}{uuid4()}:web",
        f"{namespace}analytics:files_listed:{uuid4()}:web",
        f"throttle:{uuid4()}",
    ]
    keys = flag_keys + retained_keys
    output = StringIO()
    cache.set_many(dict.fromkeys(keys, True), timeout=60)
    try:
        with capture_audit() as events:
            call_command("clear_analytics_cache", stdout=output)

        assert cache.get_many(keys) == dict.fromkeys(retained_keys, True)
        assert "2 matches" in output.getvalue()
        [event] = find_events(events, "management.command")
        assert event["lasuite"]["outcome"] == "success"
        assert event["lasuite"]["details"]["matched"] == 2
    finally:
        cache.delete_many(keys)


def test_clear_analytics_cache_requires_redis(settings):
    """Fail and audit the outcome when selective deletion is unavailable."""
    settings.CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    }
    with capture_audit() as events, pytest.raises(CommandError, match="django-redis"):
        call_command("clear_analytics_cache")

    [event] = find_events(events, "management.command")
    assert event["lasuite"]["outcome"] == "failure"
