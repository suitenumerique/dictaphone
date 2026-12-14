"""Pluggable analytics and per-user feature flags."""

import logging
from functools import lru_cache
from threading import Lock
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.core.signals import setting_changed
from django.dispatch import receiver
from django.utils.module_loading import import_string

from .base import AnalyticsBackend, NoOpAnalytics
from .events import AnalyticsEvent
from .user_feature_flags import UserFeatureFlag

__all__ = [
    "AnalyticsBackend",
    "AnalyticsEvent",
    "UserFeatureFlag",
    "capture",
    "capture_event",
    "capture_files_listed",
    "get_analytics",
    "identify",
    "is_user_feature_flag_enabled",
]

logger = logging.getLogger(__name__)
_backend_lock = Lock()


@lru_cache(maxsize=1)
def _load_analytics() -> AnalyticsBackend:
    backend_path = settings.ANALYTICS_BACKEND
    options = dict(settings.ANALYTICS_BACKEND_SETTINGS)
    if not backend_path and settings.POSTHOG_ENABLED:
        # Keep existing deployments working with their PostHog environment variables.
        backend_path = "core.analytics.posthog.PostHogAnalytics"
        options.setdefault("api_key", settings.POSTHOG_API_KEY)
        options.setdefault("host", settings.POSTHOG_API_HOST)

    backend_class = import_string(backend_path) if backend_path else NoOpAnalytics
    return backend_class(**options)


def get_analytics() -> AnalyticsBackend:
    """Load the configured backend on first use and share it across the process."""
    # Concurrent first requests must share one client and its event buffer.
    with _backend_lock:
        return _load_analytics()


@receiver(setting_changed)
def _reset_analytics(setting, **_kwargs):
    """Reload analytics when Django overrides its configuration."""
    if setting in {
        "ANALYTICS_BACKEND",
        "ANALYTICS_BACKEND_SETTINGS",
        "POSTHOG_ENABLED",
        "POSTHOG_API_KEY",
        "POSTHOG_API_HOST",
    }:
        with _backend_lock:
            _load_analytics.cache_clear()


def identify(user, properties: dict[str, Any] | None = None) -> None:
    """Associate traits with the identified user."""
    get_analytics().identify(user, properties)


def capture(
    user, event: AnalyticsEvent, properties: dict[str, Any] | None = None
) -> None:
    """Record an event performed by the identified user."""
    get_analytics().capture(user, event, properties)


def is_user_feature_flag_enabled(user, feature_name: UserFeatureFlag) -> bool:
    """Return whether the configured backend explicitly enables the flag."""
    return get_analytics().is_user_feature_enabled(user, feature_name)


def capture_event(
    event_name: AnalyticsEvent, *, user, properties: dict[str, Any] | None = None
) -> None:
    """Capture an identified user's event with Dictaphone's person properties."""
    # Background jobs can complete for files without a creator.
    if user is None or not user.is_authenticated:
        return

    properties = properties or {}
    capture(
        user,
        event_name,
        {
            **properties,
            "$set": {
                "name": user.full_name,
                "email": user.email,
                "sub": user.sub,
                **properties.get("$set", {}),
            },
        },
    )


def capture_files_listed(*, user, client_source: str) -> None:
    """Update access status at most once per hour for each user and client source."""
    if not user.is_authenticated:
        return

    try:
        if isinstance(get_analytics(), NoOpAnalytics):
            return
        # Atomic on the shared cache, with a separate allowance per client source.
        if cache.add(
            f"analytics:files_listed:{user.pk}:{client_source}", True, timeout=3600
        ):
            capture_event(
                AnalyticsEvent.FILES_LISTED,
                user=user,
                properties={
                    "client_source": client_source,
                    "$set": {"access_status": user.access_status},
                },
            )
    except Exception:  # pylint: disable=broad-exception-caught
        # Analytics/cache outages must not prevent users from listing files.
        logger.exception("Failed to capture files_listed analytics")
