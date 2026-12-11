"""Tests for frontend configuration endpoint."""

from django.test import Client

import pytest

from core.factories import UserFactory

pytestmark = pytest.mark.django_db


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
