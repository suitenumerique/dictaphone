"""File listing refreshes analytics once per hour for each user and client source."""

import socket
from unittest import mock

from django.core.cache import cache

import pytest
from freezegun import freeze_time
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from core import factories

pytestmark = pytest.mark.django_db
URL = "/api/v1.0/files/"


@pytest.fixture(name="analytics_settings", autouse=True)
def fixture_analytics_settings(settings):
    """Enable analytics with an isolated cache and no external PostHog calls."""
    settings.POSTHOG_ENABLED = True
    settings.POSTHOG_API_KEY = "phc_test"
    settings.POSTHOG_API_HOST = "https://posthog.example.com"
    settings.OIDC_ALLOWED_ROLES = ["allowed"]
    settings.CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    }
    cache.clear()
    with mock.patch("core.analytics.posthog.Posthog") as posthog:
        yield posthog.return_value.capture
    cache.clear()


@pytest.mark.parametrize(
    "roles, access_status",
    [(["allowed"], "allowed"), ([], "restricted"), (None, "unknown")],
)
def test_list_sets_access_status_person_property(
    analytics_settings, roles, access_status
):
    """All access statuses receive an identified person update."""
    user = factories.UserFactory(oidc_roles=roles)
    client = APIClient()
    client.force_authenticate(user)

    assert client.get(URL).status_code == 200

    analytics_settings.assert_called_once_with(
        event="files_listed",
        distinct_id=str(user.pk),
        properties={
            "_hostname": socket.gethostname(),
            "client_source": "web",
            "$set": {
                "name": user.full_name,
                "email": user.email,
                "sub": user.sub,
                "access_status": access_status,
            },
        },
    )


@pytest.mark.parametrize("client_source", ["web", "mobile"])
def test_list_analytics_client_source(analytics_settings, client_source):
    """Session and JWT authentication identify the existing web and mobile clients."""
    user = factories.UserFactory()
    client = APIClient()
    if client_source == "mobile":
        token = RefreshToken.for_user(user).access_token
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    else:
        client.force_login(user)

    assert client.get(URL).status_code == 200
    analytics_settings.assert_called_once()
    properties = analytics_settings.call_args.kwargs["properties"]
    assert properties["client_source"] == client_source
    assert "client_source" not in properties["$set"]


def test_list_analytics_hourly_per_user_and_client_source(analytics_settings):
    """Each user and client source has an allowance that expires after one hour."""
    user = factories.UserFactory(oidc_roles=[])
    other_user = factories.UserFactory(oidc_roles=["allowed"])
    client = APIClient()
    client.force_authenticate(user)

    with freeze_time("2026-11-04T12:00:00Z") as clock:
        assert client.get(URL).status_code == 200
        clock.tick(3599)
        user.oidc_roles = ["allowed"]
        user.save(update_fields=["oidc_roles"])
        assert client.get(URL + "?is_creator_me=true").status_code == 200
        assert analytics_settings.call_count == 1

        # Switching clients grants the same user a separate hourly event.
        client.force_authenticate(user=None)
        token = RefreshToken.for_user(user).access_token
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        assert client.get(URL).status_code == 200
        assert analytics_settings.call_count == 2
        assert (
            analytics_settings.call_args.kwargs["properties"]["client_source"]
            == "mobile"
        )
        assert client.get(URL).status_code == 200
        assert analytics_settings.call_count == 2
        client.credentials()

        client.force_authenticate(other_user)
        assert client.get(URL).status_code == 200
        assert analytics_settings.call_count == 3

        clock.tick(1)
        client.force_authenticate(user)
        assert client.get(URL).status_code == 200
        assert analytics_settings.call_count == 4
        assert analytics_settings.call_args.kwargs["distinct_id"] == str(user.pk)
        assert (
            analytics_settings.call_args.kwargs["properties"]["$set"]["access_status"]
            == "allowed"
        )


def test_list_analytics_anonymous(analytics_settings):
    """Rejected anonymous requests do not emit analytics."""
    assert APIClient().get(URL).status_code == 401
    analytics_settings.assert_not_called()


def test_list_analytics_disabled(settings, analytics_settings):
    """Disabled analytics does not consume the user's hourly allowance."""
    client = APIClient()
    client.force_authenticate(factories.UserFactory())
    settings.POSTHOG_ENABLED = False
    assert client.get(URL).status_code == 200
    analytics_settings.assert_not_called()

    settings.POSTHOG_ENABLED = True
    assert client.get(URL).status_code == 200
    analytics_settings.assert_called_once()


@pytest.mark.parametrize("failure", ["cache", "posthog"])
def test_list_analytics_failure_does_not_break_listing(failure, analytics_settings):
    """Cache and analytics failures leave the list endpoint available."""
    client = APIClient()
    client.force_authenticate(factories.UserFactory())
    if failure == "posthog":
        analytics_settings.side_effect = RuntimeError("unavailable")
    cache_error = RuntimeError("unavailable") if failure == "cache" else None
    with mock.patch(
        "core.analytics.cache.add", return_value=True, side_effect=cache_error
    ):
        assert client.get(URL).status_code == 200
