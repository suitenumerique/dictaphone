"""Include the associated account in Django session audit events."""

from typing import TYPE_CHECKING

from django.contrib.auth.signals import user_logged_in, user_logged_out
from django.http import HttpRequest

from lasuite.future.logging import audit
from lasuite.future.logging.audit.actor import auth_method_for_backend
from lasuite.future.logging.audit.apps import AuditConfig
from lasuite.future.logging.audit.signals import (
    LOGIN_ACTION,
    LOGOUT_ACTION,
    get_login_backend,
)

if TYPE_CHECKING:
    from core.models import User


def audit_session_login(request: HttpRequest, user: "User", **_kwargs: object) -> None:
    """Audit the authenticated account and the backend that signed it in."""
    backend = get_login_backend(request, user)
    audit.log(
        LOGIN_ACTION,
        request=request,
        actor=user,
        user_target=user,
        auth_method=auth_method_for_backend(backend),
        auth_backend=backend,
    )


def audit_session_logout(
    request: HttpRequest, user: "User | None", **_kwargs: object
) -> None:
    """Audit the account whose session ended, when Django supplies one."""
    if user is not None:
        audit.log(LOGOUT_ACTION, request=request, actor=user, user_target=user)


class AccountAuditConfig(AuditConfig):
    """Install account-aware receivers for successful session authentication."""

    def ready(self) -> None:
        """Replace the shared success receivers to emit one event per signal."""
        super().ready()
        user_logged_in.disconnect(dispatch_uid="audit.user_logged_in")
        user_logged_out.disconnect(dispatch_uid="audit.user_logged_out")
        user_logged_in.connect(audit_session_login, dispatch_uid="audit.user_logged_in")
        user_logged_out.connect(
            audit_session_logout, dispatch_uid="audit.user_logged_out"
        )
