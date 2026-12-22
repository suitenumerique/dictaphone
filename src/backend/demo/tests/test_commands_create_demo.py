"""Test the `create_demo` management command"""

from django.core.management import call_command
from django.test import override_settings

import pytest
from lasuite.future.logging.audit.testing import capture_audit, find_events

from core import models

pytestmark = pytest.mark.django_db


@override_settings(DEBUG=True)
def test_commands_create_demo(django_capture_on_commit_callbacks, settings):
    """The create_demo management command should create objects as expected."""
    settings.AUDIT_LOG_PERSONAL_DATA = True
    with capture_audit() as events, django_capture_on_commit_callbacks(execute=True):
        call_command("create_demo")

    assert models.User.objects.count() == 100
    [command] = find_events(events, "management.command")
    assert command["event"]["outcome"] == "success"
    assert command["lasuite"]["details"]["command"] == "create_demo"
    assert command["lasuite"]["details"]["users_created"] == 100
    creates = find_events(events, "user.demo.create")
    assert len(creates) == 100
    assert {
        event["user"]["target"]["id"]: event["user"]["target"]["email"]
        for event in creates
    } == {
        str(pk): email for pk, email in models.User.objects.values_list("pk", "email")
    }
