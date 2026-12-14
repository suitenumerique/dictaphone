"""Dictaphone core API endpoints"""

from urllib.parse import urljoin

from django.conf import settings
from django.core.exceptions import ValidationError
from django.middleware.csrf import get_token
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache

from rest_framework import exceptions as drf_exceptions
from rest_framework import views as drf_views
from rest_framework.decorators import api_view
from rest_framework.exceptions import NotAuthenticated
from rest_framework.response import Response

from core.analytics import UserFeatureFlag, is_user_feature_flag_enabled
from core.configuration import get_profile_for_email


def exception_handler(exc, context):
    """Handle Django ValidationError as an accepted exception.

    For the parameters, see ``exception_handler``
    This code comes from twidi's gist:
    https://gist.github.com/twidi/9d55486c36b6a51bdcb05ce3a763e79f
    """
    if isinstance(exc, ValidationError):
        if hasattr(exc, "message_dict"):
            detail = exc.message_dict
        elif hasattr(exc, "message"):
            detail = exc.message
        elif hasattr(exc, "messages"):
            detail = exc.messages
        else:
            detail = ""

        exc = drf_exceptions.ValidationError(detail=detail)

    return drf_views.exception_handler(exc, context)


# pylint: disable=unused-argument
@never_cache
@api_view(["GET"])
def get_app_configuration(request):
    """Return client configuration, including the current user's rollout flags."""
    profile = get_profile_for_email(
        request.user.email if request.user.is_authenticated else None
    )
    config = {
        "LANGUAGE_CODE": settings.LANGUAGE_CODE,
        "restricted_access_message": settings.RESTRICTED_ACCESS_MESSAGE,
        "restricted_access_documentation_url": settings.RESTRICTED_ACCESS_DOCUMENTATION_URL,
        "rate_limit_ai_transcription_audio_hours_per_24h": (
            settings.RATE_LIMIT_AI_TRANSCRIPTION_AUDIO_HOURS_PER_24H
        ),
        "audio_recording": {
            "max_count_by_user": settings.FILE_UPLOAD_MAX_COUNT_BY_USER,
            "max_size": settings.FILE_UPLOAD_MAX_SIZE,
            "allowed_extensions": settings.FILE_UPLOAD_ALLOWED_EXTENSIONS,
            "allowed_mimetypes": settings.FILE_UPLOAD_ALLOWED_MIMETYPES,
            "max_duration_seconds": settings.FILE_UPLOAD_MEDIA_MAX_DURATION_SECONDS
            - 60,  # A bit of margin for error
        },
        "data_policy": {
            "is_relative_to_user": request.user.is_authenticated,
            "file_auto_hard_delete_after_days": profile.file_auto_hard_delete_after_days,
            "original_file_data_delete_after_days": profile.original_file_data_delete_after_days,
        },
        "mobile_app": {
            "ios_download_link": settings.MOBILE_APP_IOS_DOWNLOAD_LINK,
            "android_download_link": settings.MOBILE_APP_ANDROID_DOWNLOAD_LINK,
            "ios_version": settings.MOBILE_APP_IOS_VERSION,
            "ios_min_version": settings.MOBILE_APP_IOS_MIN_VERSION,
            "android_version": settings.MOBILE_APP_ANDROID_VERSION,
            "android_min_version": settings.MOBILE_APP_ANDROID_MIN_VERSION,
        },
    }
    config.update(settings.FRONTEND_CONFIGURATION)
    config.update(
        recording_participant_count_enabled=(
            settings.RECORDING_PARTICIPANT_COUNT_ENABLED
            or is_user_feature_flag_enabled(
                request.user, UserFeatureFlag.RECORDING_PARTICIPANT_COUNT_ENABLED
            )
        ),
        recording_max_participant_count=settings.RECORDING_MAX_PARTICIPANT_COUNT,
        docs_integration_enabled=profile.docs_integration_enabled,
        # Released mobile clients use this key to decide whether to offer creation.
        docs_integration_supports_synchroneous_calls=profile.docs_integration_enabled,
        transcript_action=(
            profile.transcript_action.model_dump(mode="json", exclude_none=True)
            if request.user.is_authenticated and profile.transcript_action
            else None
        ),
    )
    return Response(config)


@api_view(["GET"])
def get_mobile_app_download_page(request):
    """Redirect to the mobile app download page based on user agent."""
    user_agent = request.META.get("HTTP_USER_AGENT", "").lower()

    if "iphone" in user_agent or "ipad" in user_agent or "ios" in user_agent:
        return redirect(settings.MOBILE_APP_IOS_DOWNLOAD_LINK)

    if "android" in user_agent:
        return redirect(settings.MOBILE_APP_ANDROID_DOWNLOAD_LINK)

    return redirect(urljoin(settings.LOGIN_REDIRECT_URL, "/download-mobile-app"))
