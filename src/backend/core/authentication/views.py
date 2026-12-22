"""PKCE OIDC Authentication Views"""

import logging
import secrets
from urllib.parse import urljoin, urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.http import HttpResponseRedirect

from lasuite.future.logging import audit
from lasuite.oidc_login.views import (
    OIDCAuthenticationCallbackView,
    OIDCAuthenticationRequestView,
)
from mozilla_django_oidc.utils import generate_code_challenge
from pydantic import ValidationError
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.settings import api_settings as jwt_settings
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken
from rest_framework_simplejwt.views import TokenBlacklistView, TokenRefreshView

from core.authentication.backends import OIDCRegistrationRestricted
from core.authentication.schemas import (
    PKCEAuthenticationRequestModel,
    PKCETokenExchangeModel,
)
from core.authentication.throttling import (
    FailedRequestThrottleMixin,
    PKCETokenExchangeThrottle,
)
from core.utils import update_url_query_params

logger = logging.getLogger(__name__)
User = get_user_model()


PKCE_AUTH_CODE_CACHE_KEY_PREFIX = "pkce-auth-code"
AUTHORIZATION_CODE_SIZE = 64


def get_pkce_authorization_code_cache_key(code: str) -> str:
    """Generate cache key for PKCE authorization code"""
    return f"{PKCE_AUTH_CODE_CACHE_KEY_PREFIX}:{code}"


def is_mobile_login_url(url: str) -> bool:
    """Check if URL is for mobile login"""
    return urlsplit(url).path == "/mobile-login"


class PKCEOIDCAuthenticationRequestView(OIDCAuthenticationRequestView):
    """
    Handles PKCE (Proof Key for Code Exchange) OpenID Connect authentication requests.

    This view extends the OIDCAuthenticationRequestView to add functionality for
    handling PKCE-specific parameters during OpenID Connect authentication flows.
    It validates and processes PKCE-related attributes from the incoming request,
    ensuring compliance with PKCE standards. If `response_type` is "code", the
    view validates the PKCE parameters (`code_challenge`, `code_challenge_method`,
    and `state`) and stores them in the user's session.

    Methods
    -------
    get(request)
        Handles GET requests by extending the behavior of the parent class and
        managing PKCE-specific parameters when applicable.
    """

    def get(self, request):
        response = super().get(request)

        if request.GET.get("response_type", None) != "code":
            return response

        try:
            pkce_data = PKCEAuthenticationRequestModel.model_validate(
                {
                    "code_challenge": request.GET.get("code_challenge"),
                    "code_challenge_method": request.GET.get(
                        "code_challenge_method",
                        "S256",
                    ),
                    "state": request.GET.get("state"),
                }
            )
        except ValidationError as e:
            return Response(
                {"detail": "Invalid pkce request parameters.", "errors": e.errors()},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # We store the info in the session for use in the callback
        request.session["pkce_oidc_response_type"] = "code"
        request.session["pkce_oidc_data"] = pkce_data.model_dump()
        request.session.save()
        return response


class MobileFriendlyRedirect(HttpResponseRedirect):
    """Redirect that allows mobile deep link schemes."""

    @property
    def allowed_schemes(self) -> list[str]:
        """Add the mobile deep link prefix to the allowed schemes list"""
        return [
            *HttpResponseRedirect.allowed_schemes,
            settings.MOBILE_DEEP_LINK_SCHEME.split(":")[0],
        ]


class OIDCAuthenticationCallbackWithPkceView(OIDCAuthenticationCallbackView):
    """
    Handles the PKCE (Proof Key for Code Exchange) authentication callback.

    This view extends the base OIDCAuthenticationCallbackView to add support
    for the PKCE extension, which is primarily used in mobile application
    authentication flows. It adds a layer of security to the
    OAuth 2.0 protocol by generating a one-time use authorization code tied
    to the mobile application's specific client state.


    Methods
    -------
    login_success()
        Handles the successful login process, verifies PKCE-related session
        data, generates an authorization code, stores it in a cache with user
        and PKCE parameters, and redirects to the appropriate mobile deep link URL.
    """

    def get(self, request):
        """Send rejected signups to the frontend without creating an account."""
        try:
            return super().get(request)
        except OIDCRegistrationRestricted:
            # Use the configured frontend origin, including for mobile and silent
            # login; the session's next URL must not bypass the restricted page.
            frontend_url = self.get_settings("LOGIN_REDIRECT_URL_FAILURE", "/") or "/"
            response = HttpResponseRedirect(
                urljoin(frontend_url, "/restricted?access_denied=1")
            )
            audit.log(
                "user.registration",
                request=request,
                actor=None,
                auth_method="oidc",
                outcome=audit.Outcome.DENIED,
                reason=audit.Reason.PERMISSION_DENIED,
                status_code=response.status_code,
            )
            return response

    def login_success(self):
        """Handles successful login callback."""
        res = super().login_success()
        if self.request.session.pop("pkce_oidc_response_type", None) != "code":
            logger.info(
                "PKCE response type not 'code', defaulting to usual login success response"
            )
            return res

        pkce_data = self.request.session.pop("pkce_oidc_data", None)
        self.request.session.save()
        if not pkce_data:
            logger.error("No PKCE data found in session")
            return self.login_failure()

        authorization_code = secrets.token_urlsafe(AUTHORIZATION_CODE_SIZE)
        cache.set(
            get_pkce_authorization_code_cache_key(authorization_code),
            {
                "user_id": self.user.pk,
                "code_challenge": pkce_data["code_challenge"],
                "code_challenge_method": pkce_data["code_challenge_method"],
            },
            timeout=settings.AUTH_PKCE_CACHE_TTL_SECONDS,
        )

        if not is_mobile_login_url(res.url):
            logger.warning(
                "PKCE mobile callback did not resolve to the expected mobile login URL"
            )
            return self.login_failure()

        logger.info(
            "Mobile login successful, redirecting to mobile app for user %s",
            self.user.pk,
        )
        mobile_redirect = update_url_query_params(
            settings.MOBILE_DEEP_LINK_SCHEME,
            {"code": [authorization_code], "state": [pkce_data["state"]]},
        )
        return MobileFriendlyRedirect(mobile_redirect)

    def login_failure(self):
        logger.info("Login failed")
        return super().login_failure()


class PKCEOAuthTokenExchangeView(
    FailedRequestThrottleMixin, audit.AuditViewMixin, APIView
):
    """
    Handles PKCE OAuth token exchange requests.

    This API view is designed to facilitate PKCE (Proof Key for Code Exchange)
    token exchange. It validates the incoming request, checks the authorization code,
    and generates access and refresh tokens for authenticated users. The view ensures
    security by performing stringent validation on the code verifier against the
    computed challenge.

    Attributes:
        permission_classes (list): List of permissions for the view. Defaults to AllowAny.
        authentication_classes (list): List of authentication methods for the view.
            This view requires no authentication.

    Methods:
        post: Handles POST requests for the PKCE token exchange process, validates
            parameters, and returns tokens upon successful verification.
    """

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [PKCETokenExchangeThrottle]
    audit_methods = {
        "post": audit.Action(
            "user.mobile_login",
            category=audit.EventCategory.AUTHENTICATION,
            types=(audit.EventType.START,),
        )
    }
    # A browser session does not authenticate the caller of this endpoint.
    audit_actor = None

    def get_audit_fields(self, status_code, error=None):
        """Use fixed diagnostics because request errors may contain credentials."""
        fields = super().get_audit_fields(status_code, error)
        fields["auth_method"] = "oidc"
        if "failure_code" in fields:
            # Credential rejections use HTTP 400 in the token exchange API.
            fields["outcome"] = audit.Outcome.DENIED
            fields["reason"] = audit.Reason.AUTHENTICATION_FAILED
        return fields

    def post(self, request) -> Response:
        """Handles request for PKCE OAuth token exchange."""
        try:
            request_data = PKCETokenExchangeModel.model_validate(request.data)
        except ValidationError as e:
            return Response(
                {"detail": "Invalid pkce request parameters.", "errors": e.errors()},
                status=status.HTTP_400_BAD_REQUEST,
            )

        cache_key = get_pkce_authorization_code_cache_key(request_data.code)
        code_data = cache.get(cache_key)
        if not code_data:
            self.audit_details = {"failure_code": "invalid_or_expired_code"}
            return Response(
                {"detail": "Invalid or expired authorization code."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # We allow only 1 try
        cache.delete(cache_key)

        expected_challenge = code_data["code_challenge"]
        method = code_data.get("code_challenge_method", "S256")

        computed_challenge = generate_code_challenge(request_data.code_verifier, method)
        if not secrets.compare_digest(computed_challenge, expected_challenge):
            self.audit_details = {"failure_code": "invalid_code_verifier"}
            return Response(
                {"detail": "Invalid code_verifier."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = User.objects.filter(pk=code_data["user_id"], is_active=True).first()
        if not user:
            self.audit_details = {"failure_code": "invalid_code_user"}
            return Response(
                {"detail": "Invalid authorization code user."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        refresh = RefreshToken.for_user(user)
        response = Response(
            {
                "refresh": str(refresh),
                "access": str(refresh.access_token),
            }
        )
        self.audit_actor = user
        self.audit_user_target = user
        return response


class AuditedTokenRefreshView(audit.AuditViewMixin, TokenRefreshView):
    """Audit mobile refresh without serializing its tokens."""

    audit_methods = {"post": "user.token.refresh"}
    audit_actor = None

    def finalize_response(self, request, response, *args, **kwargs):
        """Attach the account identified by the newly issued access token."""
        if request.method == "POST" and response.status_code == status.HTTP_200_OK:
            token = AccessToken(response.data["access"], verify=False)
            self.audit_actor = User.objects.filter(
                **{jwt_settings.USER_ID_FIELD: token[jwt_settings.USER_ID_CLAIM]}
            ).first()
            self.audit_user_target = self.audit_actor
        return super().finalize_response(request, response, *args, **kwargs)

    def get_audit_fields(self, status_code, error=None):
        """Treat rejected refresh credentials as denials."""
        fields = super().get_audit_fields(status_code, error)
        fields["auth_method"] = "jwt"
        if (
            status.HTTP_400_BAD_REQUEST
            <= status_code
            < status.HTTP_500_INTERNAL_SERVER_ERROR
        ):
            fields["outcome"] = audit.Outcome.DENIED
        return fields


class AuditedTokenBlacklistView(audit.AuditViewMixin, TokenBlacklistView):
    """Audit the mobile token revocation endpoint without recording token values."""

    audit_methods = {"post": "user.token.revoke"}
    audit_actor = None

    def get_audit_fields(self, status_code, error=None):
        """Identify the token owner only when the revocation serializer accepted it."""
        fields = super().get_audit_fields(status_code, error)
        fields["auth_method"] = "jwt"
        if status_code == status.HTTP_200_OK:
            # The blacklist serializer has already verified the token and its claims.
            token = RefreshToken(self.request.data["refresh"].strip(), verify=False)
            fields["actor"] = (
                User.objects.filter(
                    **{jwt_settings.USER_ID_FIELD: token[jwt_settings.USER_ID_CLAIM]}
                ).first()
                if jwt_settings.USER_ID_CLAIM in token
                else None
            )
            fields["user_target"] = fields["actor"]
        return fields
