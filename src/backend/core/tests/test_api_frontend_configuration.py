"""Tests for frontend configuration endpoint."""

from unittest.mock import patch

from django.core.cache import cache
from django.test import Client

import pytest
from lasuite.future.logging.audit.testing import capture_audit, find_events

from core.analytics import UserFeatureFlag
from core.factories import UserFactory

pytestmark = pytest.mark.django_db
PARTICIPANT_COUNT_FLAG = UserFeatureFlag.RECORDING_PARTICIPANT_COUNT_ENABLED


def test_frontend_configuration_contains_mobile_apps(settings):
    """Frontend configuration should expose mobile app version settings."""
    settings.MOBILE_APP_IOS_VERSION = "1.2.0"
    settings.MOBILE_APP_IOS_MIN_VERSION = "1.1.0"
    settings.MOBILE_APP_ANDROID_VERSION = "2.3.0"
    settings.MOBILE_APP_ANDROID_MIN_VERSION = "2.0.0"

    response = Client().get("/api/v1.0/config/")

    assert response.status_code == 200
    assert response.json()["mobile_app"] == {
        "ios_version": "1.2.0",
        "ios_min_version": "1.1.0",
        "android_version": "2.3.0",
        "android_min_version": "2.0.0",
        "android_download_link": "https://example.com/android-app-download-link",
        "ios_download_link": "https://example.com/ios-app-download-link",
    }


def test_frontend_configuration_exposes_gaufre_api_url(settings):
    """The app launcher service list can be configured without a rebuild."""
    response = Client().get("/api/v1.0/config/")

    assert response.status_code == 200
    assert (
        response.json()["gaufre_api_url"]
        == "https://lasuite.numerique.gouv.fr/api/services"
    )

    settings.FRONTEND_CONFIGURATION = {
        "gaufre_api_url": "https://gaufre.example.com/api/services"
    }

    response = Client().get("/api/v1.0/config/")

    assert response.status_code == 200
    assert (
        response.json()["gaufre_api_url"]
        == "https://gaufre.example.com/api/services"
    )


def test_frontend_configuration_exposes_base_settings(settings):
    """Frontend configuration should include base app settings and frontend overrides."""
    settings.LANGUAGE_CODE = "fr-fr"
    settings.RATE_LIMIT_AI_TRANSCRIPTION_AUDIO_HOURS_PER_24H = 24
    settings.FILE_AUTO_HARD_DELETE_AFTER_DAYS = 365
    settings.ORIGINAL_FILE_DATA_DELETE_AFTER_DAYS = 31
    settings.DOCS_INTEGRATION_ENABLED = True
    settings.FRONTEND_CONFIGURATION = {"feature_flags": {"new_editor": True}}

    response = Client().get("/api/v1.0/config/")

    assert response.status_code == 200
    content = response.json()
    assert content["LANGUAGE_CODE"] == "fr-fr"
    assert content["rate_limit_ai_transcription_audio_hours_per_24h"] == 24
    assert content["data_policy"] == {
        "is_relative_to_user": False,
        "file_auto_hard_delete_after_days": 365,
        "original_file_data_delete_after_days": 31,
    }
    assert content["docs_integration_enabled"] is True
    assert content["docs_integration_supports_synchroneous_calls"] is True
    assert content["feature_flags"] == {"new_editor": True}
    assert content["recording_participant_count_enabled"] is False
    assert content["recording_max_participant_count"] == 20


def test_frontend_configuration_enables_recording_participant_count(settings):
    """The recording prompt can be enabled for both clients through app config."""
    settings.RECORDING_PARTICIPANT_COUNT_ENABLED = True
    settings.RECORDING_MAX_PARTICIPANT_COUNT = 25

    response = Client().get("/api/v1.0/config/")

    assert response.status_code == 200
    config = response.json()
    assert config["recording_participant_count_enabled"] is True
    assert config["recording_max_participant_count"] == 25


@pytest.mark.parametrize(
    "value, enabled", [(True, True), (False, False), ("test", False)]
)
def test_frontend_configuration_uses_static_feature_flags(settings, value, enabled):
    """Deployments can configure the flag without an analytics provider."""
    settings.ANALYTICS_BACKEND_SETTINGS = {
        "feature_flags": {PARTICIPANT_COUNT_FLAG: value}
    }

    response = Client().get("/api/v1.0/config/")

    assert response.json()["recording_participant_count_enabled"] is enabled


@patch("core.analytics.posthog.Posthog")
def test_frontend_configuration_caches_posthog_flags_for_each_user(posthog, settings):
    """Use only the current authenticated user's cached PostHog result."""
    settings.ANALYTICS_BACKEND = "core.analytics.posthog.PostHogAnalytics"
    settings.ANALYTICS_BACKEND_SETTINGS = {"api_key": "phc_test"}
    settings.CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    }
    cache.clear()
    evaluate = posthog.return_value.evaluate_flags
    direct_flag = UserFeatureFlag.EXPERIMENTAL_DIRECT_TRANSCRIPTION
    evaluate.return_value.get_flag.side_effect = [True, False, False, False]

    client = Client()
    url = "/api/v1.0/config/"
    assert client.get(url).json()["recording_participant_count_enabled"] is False
    evaluate.assert_not_called()

    first_user, second_user = UserFactory.create_batch(2)
    with capture_audit() as events:
        client.force_login(first_user)
        assert client.get(url).json()["recording_participant_count_enabled"] is True
        evaluate.assert_called_once_with(
            str(first_user.pk), flag_keys=[PARTICIPANT_COUNT_FLAG, direct_flag]
        )
        client.force_login(second_user)
        assert client.get(url).json()["recording_participant_count_enabled"] is False
        evaluate.assert_called_with(
            str(second_user.pk), flag_keys=[PARTICIPANT_COUNT_FLAG, direct_flag]
        )
        client.force_login(first_user)
        assert client.get(url).json()["recording_participant_count_enabled"] is True
    assert evaluate.call_count == 2
    evaluations = find_events(events, "analytics.feature_flags.evaluate")
    assert [event["lasuite"]["outcome"] for event in evaluations] == [
        "success",
        "success",
    ]


@patch("core.analytics.posthog.Posthog")
def test_frontend_configuration_survives_posthog_failure(posthog, settings):
    """An unavailable flag disables the prompt and records a safe diagnostic."""
    settings.ANALYTICS_BACKEND = "core.analytics.posthog.PostHogAnalytics"
    settings.ANALYTICS_BACKEND_SETTINGS = {"api_key": "phc_test"}
    settings.CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    }
    posthog.return_value.evaluate_flags.side_effect = RuntimeError("provider details")
    user = UserFactory()
    client = Client()
    client.force_login(user)

    with capture_audit() as events:
        response = client.get("/api/v1.0/config/")

    assert response.status_code == 200
    assert response.json()["recording_participant_count_enabled"] is False
    [event] = find_events(events, "analytics.feature_flags.evaluate")
    assert event["lasuite"]["outcome"] == "failure"
    assert event["user"]["id"] == str(user.pk)
    assert event["error"] == {
        "message": "feature_flags_lookup_failed",
        "type": "RuntimeError",
    }


@pytest.mark.parametrize(
    "disabled_logo",
    [{}, {"disabled_logo_url": "https://editor.example/logo-disabled.png"}],
)
def test_frontend_configuration_uses_authenticated_user_domain_profile(
    settings, disabled_logo
):
    """The frontend receives the policy selected for the logged-in user's domain."""
    settings.DOCS_INTEGRATION_ENABLED = True
    settings.FRONTEND_CONFIGURATION = {
        "docs_integration_supports_synchroneous_calls": True
    }
    settings.DATA_POLICY_CONFIGURATIONS = {
        "default": {"default": True},
        "partner": {
            "domains": ["partner.example"],
            "bucket": "default",
            "file_auto_hard_delete_after_days": 90,
            "original_file_data_delete_after_days": 14,
            "docs_integration_enabled": False,
            "transcript_action": {
                "url": "https://editor.example/new",
                "logo_url": "https://editor.example/logo.png",
                **disabled_logo,
                "label": "Copy and open in Editor",
                "translations": {"fr_FR": "Copier et ouvrir dans Editor"},
            },
        },
        "docs": {"domains": ["docs.example"], "docs_integration_enabled": True},
    }
    client = Client()
    client.force_login(UserFactory(email="person@partner.example"))

    response = client.get("/api/v1.0/config/")

    assert response.status_code == 200
    config = response.json()
    assert config["data_policy"] == {
        "is_relative_to_user": True,
        "file_auto_hard_delete_after_days": 90,
        "original_file_data_delete_after_days": 14,
    }
    assert config["docs_integration_enabled"] is False
    assert config["docs_integration_supports_synchroneous_calls"] is False
    assert config["transcript_action"] == {
        "url": "https://editor.example/new",
        "logo_url": "https://editor.example/logo.png",
        **disabled_logo,
        "label": "Copy and open in Editor",
        "translations": {"fr-fr": "Copier et ouvrir dans Editor"},
    }

    client.force_login(UserFactory(email="person@other.example"))
    other_config = client.get("/api/v1.0/config/").json()
    assert other_config["docs_integration_enabled"] is True
    assert other_config["transcript_action"] is None

    client.force_login(UserFactory(email="person@docs.example"))
    docs_config = client.get("/api/v1.0/config/").json()
    assert docs_config["docs_integration_enabled"] is True
    assert docs_config["docs_integration_supports_synchroneous_calls"] is True


def test_frontend_configuration_exposes_file_upload_settings(settings):
    """Independent upload settings keep the existing API shape and duration margin."""
    settings.FILE_UPLOAD_MAX_SIZE = 524288000
    settings.FILE_UPLOAD_MAX_COUNT_BY_USER = 25
    settings.FILE_UPLOAD_MEDIA_MAX_DURATION_SECONDS = 7260
    settings.FILE_UPLOAD_ALLOWED_EXTENSIONS = [".mp3", ".wav"]
    settings.FILE_UPLOAD_ALLOWED_MIMETYPES = ["audio/mpeg", "audio/wav"]

    response = Client().get("/api/v1.0/config/")

    assert response.status_code == 200
    assert response.json()["audio_recording"] == {
        "max_size": 524288000,
        "max_count_by_user": 25,
        "max_duration_seconds": 7200,
        "allowed_extensions": [".mp3", ".wav"],
        "allowed_mimetypes": ["audio/mpeg", "audio/wav"],
    }
