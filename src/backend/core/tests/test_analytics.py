"""Tests for provider-independent user feature flags."""

from enum import StrEnum
from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache

import pytest
from lasuite.future.logging.audit.testing import capture_audit, find_events

from core.analytics.base import NoOpAnalytics
from core.analytics.posthog import PostHogAnalytics
from core.factories import UserFactory

FLAG_EVALUATION_ACTION = "analytics.feature_flags.evaluate"


class ExampleFlag(StrEnum):
    """Test catalog independent of the product flags."""

    ENABLED = "example-enabled"


@pytest.mark.parametrize(
    "value, enabled", [(True, True), (False, False), ("test", False)]
)
def test_static_feature_flag(value, enabled):
    """Static flags require an explicit true value and emit no evaluation event."""
    backend = NoOpAnalytics(feature_flags={"example-enabled": value})
    with capture_audit() as events:
        assert (
            backend.is_user_feature_enabled(AnonymousUser(), ExampleFlag.ENABLED)
            is enabled
        )
    assert not find_events(events, FLAG_EVALUATION_ACTION)


@pytest.fixture(name="posthog_flags")
def fixture_posthog_flags(settings):
    """Use an isolated cache and a mocked provider with a fixed flag catalog."""
    settings.CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    }
    settings.AUDIT_LOG_PERSONAL_DATA = False
    cache.clear()
    with (
        patch("core.analytics.posthog.UserFeatureFlag", ExampleFlag),
        patch("core.analytics.posthog.Posthog") as posthog,
    ):
        yield PostHogAnalytics(api_key="phc_test"), posthog.return_value.evaluate_flags


def assert_audit_account(event, user, include_personal_data):
    """Verify actor and target identity fields and opt-in personal data."""
    assert event["user"]["id"] == str(user.pk)
    assert event["lasuite"]["actor"]["sub"] == user.sub
    assert event["user"]["target"]["id"] == str(user.pk)
    assert event["lasuite"]["user_target"]["sub"] == user.sub
    if include_personal_data:
        assert event["user"]["email"] == user.email
        assert event["user"]["full_name"] == user.full_name
        assert event["user"]["target"]["email"] == user.email
    else:
        assert "email" not in event["user"]
        assert "full_name" not in event["user"]
        assert "email" not in event["user"]["target"]


@pytest.mark.parametrize("include_personal_data", [False, True])
def test_posthog_feature_flags_are_cached_per_user(
    posthog_flags, settings, include_personal_data
):
    """Audit the provider evaluation for each user on cache misses."""
    settings.AUDIT_LOG_PERSONAL_DATA = include_personal_data
    backend, evaluate = posthog_flags
    evaluate.return_value.get_flag.side_effect = [True, False]
    first_user, second_user = UserFactory.build_batch(2)

    with capture_audit() as events:
        assert not backend.get_user_feature_flags(AnonymousUser())
        evaluate.assert_not_called()
        assert backend.is_user_feature_enabled(first_user, ExampleFlag.ENABLED)
        evaluate.assert_called_once_with(
            str(first_user.pk), flag_keys=["example-enabled"]
        )
        assert not backend.is_user_feature_enabled(second_user, ExampleFlag.ENABLED)
        assert backend.is_user_feature_enabled(first_user, ExampleFlag.ENABLED)

    assert evaluate.call_count == 2
    first_event, second_event = find_events(events, FLAG_EVALUATION_ACTION)
    for event, user in ((first_event, first_user), (second_event, second_user)):
        assert_audit_account(event, user, include_personal_data)
        assert event["lasuite"]["outcome"] == "success"
        assert event["lasuite"]["details"] == {
            "flags": ["example-enabled"],
            "unavailable_flags": [],
        }


def test_posthog_audits_unavailable_flag_values(posthog_flags):
    """Record the missing flag key when PostHog cannot supply a value."""
    backend, evaluate = posthog_flags
    evaluate.return_value.get_flag.return_value = None
    user = UserFactory.build()

    with capture_audit() as events:
        assert not backend.is_user_feature_enabled(user, ExampleFlag.ENABLED)

    [event] = find_events(events, FLAG_EVALUATION_ACTION)
    assert_audit_account(event, user, include_personal_data=False)
    assert event["lasuite"]["outcome"] == "failure"
    assert event["error"] == {"message": "flag_values_unavailable"}
    assert event["lasuite"]["details"] == {
        "flags": ["example-enabled"],
        "unavailable_flags": ["example-enabled"],
    }


@pytest.mark.parametrize("include_personal_data", [False, True])
def test_posthog_audits_lookup_exceptions(
    posthog_flags, settings, include_personal_data
):
    """Record a safe code and the exception type when a lookup raises."""
    settings.AUDIT_LOG_PERSONAL_DATA = include_personal_data
    backend, evaluate = posthog_flags
    evaluate.side_effect = RuntimeError("private provider response")
    user = UserFactory.build()

    with capture_audit() as events:
        assert not backend.is_user_feature_enabled(user, ExampleFlag.ENABLED)

    [event] = find_events(events, FLAG_EVALUATION_ACTION)
    assert_audit_account(event, user, include_personal_data)
    assert event["lasuite"]["outcome"] == "failure"
    assert event["error"] == {
        "message": "feature_flags_lookup_failed",
        "type": "RuntimeError",
    }
