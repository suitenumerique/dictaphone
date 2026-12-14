"""Clear cached PostHog feature flags for all users."""

from django.conf import settings
from django.core.cache import cache
from django.core.management.base import CommandError

from lasuite.future.logging.audit.management import AuditedCommand

from core.analytics.posthog import DEFAULT_FEATURE_FLAGS_CACHE_PREFIX

# PostHog feature flag cache keys end with a user UUID. Keep the match that
# narrow even when a deployment configures a short or empty prefix.
USER_UUID_PATTERN = "-".join("[0-9a-f]" * length for length in (8, 4, 4, 4, 12))
REDIS_GLOB_ESCAPES = str.maketrans({char: f"\\{char}" for char in "\\*?[]"})


class Command(AuditedCommand):
    """Clear PostHog flag results from the shared Django Redis cache."""

    help = "Clear cached PostHog feature flags for all users"

    def handle(self, *args, **options):
        delete_pattern = getattr(cache, "delete_pattern", None)
        if delete_pattern is None:
            raise CommandError("Clearing the analytics cache requires django-redis.")

        prefix = settings.ANALYTICS_BACKEND_SETTINGS.get(
            "feature_flags_cache_prefix", DEFAULT_FEATURE_FLAGS_CACHE_PREFIX
        )
        pattern = prefix.translate(REDIS_GLOB_ESCAPES) + USER_UUID_PATTERN
        matched = delete_pattern(pattern)
        if matched is None:
            raise CommandError("The Redis cache did not confirm the clear operation.")

        # django-redis counts scan matches. Keys can expire before deletion.
        self.audit_details["matched"] = matched
        self.stdout.write(f"Cleared analytics feature flag cache ({matched} matches).")
