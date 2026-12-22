"""PostHog implementation of the analytics backend protocol."""

import logging
import socket
from collections.abc import Mapping
from functools import cached_property
from typing import Any

from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache

from lasuite.future.logging import audit
from posthog import Posthog

from ..auditing import user_audit_actor
from ..models import User
from .base import AnalyticsBackend
from .events import AnalyticsEvent
from .user_feature_flags import UserFeatureFlag

logger = logging.getLogger(__name__)
DEFAULT_FEATURE_FLAGS_CACHE_PREFIX = "analytics:user_feature_flags:"


class PostHogAnalytics(AnalyticsBackend):
    """Send events to PostHog, keyed on the user's primary key (UUID)."""

    def __init__(
        self,
        *,
        api_key: str,
        host: str = "https://eu.i.posthog.com",
        feature_flags_cache_ttl: int = 60,
        feature_flags_cache_prefix: str = DEFAULT_FEATURE_FLAGS_CACHE_PREFIX,
        **kwargs: Any,
    ) -> None:
        # Event capture is batched by default. Flag evaluation may block on a cache miss.
        self._client = Posthog(
            project_api_key=api_key,
            host=host,
            **kwargs,
        )
        self._feature_flags_cache_ttl = feature_flags_cache_ttl
        self._feature_flags_cache_prefix = feature_flags_cache_prefix

    @staticmethod
    def _distinct_id(user: User | AnonymousUser) -> str | None:
        """Return the PostHog distinct_id for a user, or None if anonymous."""
        if user is None or not getattr(user, "is_authenticated", False):
            return None
        return str(user.pk)

    @cached_property
    def _hostname(self) -> str:
        """Return the host name once for this analytics backend instance."""
        return socket.gethostname()

    def identify(self, user: User, properties: dict[str, Any] | None = None) -> None:
        """Associate traits (email, name, ...) with an identified user."""
        distinct_id = self._distinct_id(user)
        if distinct_id is None:
            return
        try:
            self._client.set(
                distinct_id=distinct_id,
                properties=properties or {},
            )
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception("PostHog identify failed")

    def capture(
        self,
        user: User,
        event: AnalyticsEvent,
        properties: dict[str, Any] | None = None,
    ) -> None:
        """Record an event performed by an identified user."""
        distinct_id = self._distinct_id(user)
        if distinct_id is None:
            return
        try:
            self._client.capture(
                distinct_id=distinct_id,
                event=str(event),
                properties={**(properties or {}), "_hostname": self._hostname},
            )
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception("PostHog capture failed for event %s", event)

    def shutdown(self) -> None:
        """Flush pending events and stop the SDK's background workers."""
        self._client.shutdown()

    def _fetch_user_feature_flags(
        self, user: User
    ) -> Mapping[UserFeatureFlag, bool | str | None]:
        """Evaluate the catalog and audit which flag values PostHog returned."""
        flag_keys = [flag.value for flag in UserFeatureFlag]
        flags = self._client.evaluate_flags(
            self._distinct_id(user), flag_keys=flag_keys
        )
        values = {flag: flags.get_flag(flag.value) for flag in UserFeatureFlag}
        unavailable = [flag.value for flag, value in values.items() if value is None]
        # The SDK can return missing values when flag evaluation fails internally.
        audit.log(
            "analytics.feature_flags.evaluate",
            actor=user_audit_actor(user),
            user_target=user,
            outcome=audit.Outcome.FAILURE if unavailable else audit.Outcome.SUCCESS,
            error="flag_values_unavailable" if unavailable else None,
            flags=flag_keys,
            unavailable_flags=unavailable,
        )
        return values

    def get_user_feature_flags(
        self, user: User | AnonymousUser
    ) -> Mapping[UserFeatureFlag, bool | str | None]:
        """Get feature flags for a user. Caches the result for a short time."""
        distinct_id = self._distinct_id(user)
        if distinct_id is None or len(UserFeatureFlag) == 0:
            return {}

        try:
            return cache.get_or_set(
                f"{self._feature_flags_cache_prefix}{distinct_id}",
                default=lambda: self._fetch_user_feature_flags(user),
                timeout=self._feature_flags_cache_ttl,
            )
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            audit.log(
                "analytics.feature_flags.evaluate",
                actor=user_audit_actor(user),
                user_target=user,
                outcome=audit.Outcome.FAILURE,
                error="feature_flags_lookup_failed",
                error_type=type(exc).__name__,
            )
            return {}
