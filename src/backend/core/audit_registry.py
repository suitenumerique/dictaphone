"""Model and authentication declarations for the shared audit log."""

from lasuite.future.logging import audit
from rest_framework_simplejwt.authentication import JWTAuthentication

from core.authentication.backends import OIDCAuthenticationBackend
from core.authentication.webhooks import AiWebhookAuthentication
from core.models import AudioJob, File

audit.register(File, user_target="creator")
audit.register(AudioJob, user_target="file_creator")
audit.register_auth_method(OIDCAuthenticationBackend, "oidc")
audit.register_auth_method(JWTAuthentication, "jwt")
audit.register_auth_method(AiWebhookAuthentication, "bearer")
