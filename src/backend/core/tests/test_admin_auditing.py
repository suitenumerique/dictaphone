"""Audit coverage for Django admin writes and bulk actions."""

from unittest.mock import patch

from django.contrib.auth.models import Permission
from django.urls import reverse

import pytest
from lasuite.future.logging.audit.testing import capture_audit, find_events

from core import factories
from core.models import (
    AccessBypassEmail,
    File,
    TranscriptionPrompt,
    TranscriptionPromptAssignment,
)

pytestmark = pytest.mark.django_db


@pytest.mark.django_db(transaction=True)
def test_file_admin_single_delete_audits_the_file_and_actor(client):
    """Audit the confirmed permanent deletion separately from storage cleanup."""
    admin_user = factories.UserFactory(
        admin_email="admin@example.com", is_staff=True, is_superuser=True
    )
    file = factories.FileFactory()
    login_response = client.post(
        reverse("admin:login"),
        {
            "username": admin_user.admin_email,
            "password": "password",
            "next": reverse("admin:index"),
        },
    )
    assert login_response.status_code == 302

    with capture_audit() as events:
        response = client.post(
            reverse("admin:core_file_delete", args=[file.pk]), {"post": "yes"}
        )

    assert response.status_code == 302
    [deletion] = find_events(events, "admin.file.delete")
    assert deletion["event"]["outcome"] == "success"
    assert deletion["lasuite"]["auth"]["method"] == "session"
    assert deletion["entity"]["target"]["id"] == str(file.pk)
    assert deletion["user"]["id"] == str(admin_user.pk)
    assert deletion["user"]["target"]["id"] == str(file.creator_id)
    assert deletion["lasuite"]["user_target"]["sub"] == file.creator.sub
    assert not File.objects.filter(pk=file.pk).exists()


def test_file_admin_failed_delete_audits_the_file(client):
    """Audit a failed deletion without copying its internal exception message."""
    client.force_login(factories.UserFactory(is_staff=True, is_superuser=True))
    file = factories.FileFactory()

    with (
        capture_audit() as events,
        patch(
            "core.admin.hard_delete_file", side_effect=OSError("private storage path")
        ),
        pytest.raises(OSError),
    ):
        client.post(reverse("admin:core_file_delete", args=[file.pk]), {"post": "yes"})

    [deletion] = find_events(events, "admin.file.delete")
    assert deletion["event"]["outcome"] == "failure"
    assert deletion["entity"]["target"]["id"] == str(file.pk)
    assert deletion["error"] == {"type": "builtins.OSError"}
    assert deletion["user"]["target"]["id"] == str(file.creator_id)
    assert "private storage path" not in str(deletion)


def test_user_admin_update_and_inline_file_delete_are_audited(
    client, django_capture_on_commit_callbacks, settings
):
    """The user edit path already audits inline deletions through its formset."""
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    }
    client.force_login(factories.UserFactory(is_staff=True, is_superuser=True))
    file = factories.FileFactory()
    owner = file.creator
    url = reverse("admin:core_user_change", args=[owner.pk])
    response = client.get(url)
    assert response.status_code == 200
    form = response.context["adminform"].form
    data = {field: value for field, value in form.initial.items() if value is not None}
    data["admin_email"] = "updated-admin@example.org"
    [inline] = response.context["inline_admin_formsets"]
    formset = inline.formset
    data.update(
        {
            formset.management_form.add_prefix(field): value
            for field, value in formset.management_form.initial.items()
        }
    )
    data[f"{formset.prefix}-0-id"] = str(file.pk)
    data[f"{formset.prefix}-0-DELETE"] = "on"

    with capture_audit() as events, django_capture_on_commit_callbacks(execute=True):
        response = client.post(url, data)

    assert response.status_code == 302
    [update] = find_events(events, "admin.user.update")
    [deletion] = find_events(events, "admin.file.delete")
    assert update["user"]["target"]["id"] == str(owner.pk)
    assert "admin_email" in update["lasuite"]["details"]["changed_fields"]
    assert deletion["entity"]["target"]["id"] == str(file.pk)
    assert deletion["event"]["outcome"] == "success"
    assert deletion["user"]["target"]["id"] == str(owner.pk)


@pytest.fixture(name="audited_admin_client")
def fixture_audited_admin_client(client, settings):
    """Use the registered admin views without a collected staticfiles manifest."""
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
        },
    }
    client.force_login(factories.UserFactory(is_staff=True, is_superuser=True))
    return client


def test_admin_audits_access_bypass_email_lifecycle(
    audited_admin_client, django_capture_on_commit_callbacks
):
    """Audit the creation, update, and removal of an access bypass email."""
    email = "bypass@example.org"
    with capture_audit() as events, django_capture_on_commit_callbacks(execute=True):
        creation = audited_admin_client.post(
            reverse("admin:core_accessbypassemail_add"),
            {"email": email, "is_active": "on"},
        )
        entry = AccessBypassEmail.objects.get(email=email)
        update = audited_admin_client.post(
            reverse("admin:core_accessbypassemail_change", args=[entry.pk]),
            {"email": email},
        )
        deletion = audited_admin_client.post(
            reverse("admin:core_accessbypassemail_delete", args=[entry.pk]),
            {"post": "yes"},
        )

    assert creation.status_code == update.status_code == deletion.status_code == 302
    for action in (
        "admin.accessbypassemail.create",
        "admin.accessbypassemail.update",
        "admin.accessbypassemail.delete",
    ):
        [event] = find_events(events, action)
        assert event["event"]["outcome"] == "success"
        assert event["entity"]["target"]["id"] == str(entry.pk)


def test_admin_audits_transcription_prompt_lifecycle(
    audited_admin_client, django_capture_on_commit_callbacks
):
    """Manage a default prompt and keep prompt text out of audit events."""
    with capture_audit() as events, django_capture_on_commit_callbacks(execute=True):
        created = audited_admin_client.post(
            reverse("admin:core_transcriptionprompt_add"),
            {"name": "Vocabulary", "text": "Private vocabulary", "is_default": "on"},
        )
        prompt = TranscriptionPrompt.objects.get(is_default=True)
        updated = audited_admin_client.post(
            reverse("admin:core_transcriptionprompt_change", args=[prompt.pk]),
            {"name": "Vocabulary", "text": "Revised vocabulary"},
        )
        assert TranscriptionPrompt.resolve(None) is None
        deleted = audited_admin_client.post(
            reverse("admin:core_transcriptionprompt_delete", args=[prompt.pk]),
            {"post": "yes"},
        )
    assert created.status_code == updated.status_code == deleted.status_code == 302
    for verb in ("create", "update", "delete"):
        [event] = find_events(events, f"admin.transcription_prompt.{verb}")
        assert event["event"]["outcome"] == "success"
        assert event["entity"]["target"]["id"] == str(prompt.pk)
    assert "Private vocabulary" not in str(events)
    assert "Revised vocabulary" not in str(events)


@pytest.mark.parametrize("target", ["user", "domain"])
def test_admin_replaces_transcription_prompt_assignment(
    audited_admin_client, django_capture_on_commit_callbacks, target
):
    """Adding a second prompt for the same target updates the original assignment."""
    first = TranscriptionPrompt.objects.create(name="One", text="First prompt")
    second = TranscriptionPrompt.objects.create(name="Two", text="Second prompt")
    user = factories.UserFactory(email="speaker@example.org")
    target_data = {"user": user.pk} if target == "user" else {"domain": "EXAMPLE.org."}
    add_url = reverse("admin:core_transcriptionpromptassignment_add")

    with capture_audit() as events, django_capture_on_commit_callbacks(execute=True):
        created = audited_admin_client.post(
            add_url, {"prompt": first.pk, **target_data}
        )
        assignment = TranscriptionPromptAssignment.objects.get()
        replaced = audited_admin_client.post(
            add_url, {"prompt": second.pk, **target_data}
        )
        assert TranscriptionPromptAssignment.objects.get().pk == assignment.pk
        assert TranscriptionPrompt.resolve(user) == second.text
        deleted = audited_admin_client.post(
            reverse(
                "admin:core_transcriptionpromptassignment_delete", args=[assignment.pk]
            ),
            {"post": "yes"},
        )
    assert created.status_code == replaced.status_code == deleted.status_code == 302
    assert TranscriptionPrompt.resolve(user) is None
    for verb in ("create", "update", "delete"):
        [event] = find_events(events, f"admin.transcription_prompt_assignment.{verb}")
        assert event["event"]["outcome"] == "success"
        assert event["entity"]["target"]["id"] == str(assignment.pk)


def test_admin_assignment_replacement_requires_change_permission(client):
    """Add permission alone cannot overwrite an existing assignment."""
    admin_user = factories.UserFactory(is_staff=True)
    admin_user.user_permissions.add(
        Permission.objects.get(codename="add_transcriptionpromptassignment")
    )
    client.force_login(admin_user)
    first = TranscriptionPrompt.objects.create(name="One", text="First prompt")
    second = TranscriptionPrompt.objects.create(name="Two", text="Second prompt")
    assignment = TranscriptionPromptAssignment.objects.create(
        domain="example.org", prompt=first
    )

    with capture_audit() as events:
        response = client.post(
            reverse("admin:core_transcriptionpromptassignment_add"),
            {"prompt": second.pk, "domain": "example.org"},
        )

    assert response.status_code == 403
    assignment.refresh_from_db()
    assert assignment.prompt == first
    [event] = find_events(events, "admin.transcription_prompt_assignment.update")
    assert event["lasuite"]["outcome"] == "denied"
    assert event["event"]["reason"] == "permission_denied"


def test_user_admin_confirmed_deletion_is_audited(
    audited_admin_client, django_capture_on_commit_callbacks
):
    """Record the account after a successful admin deletion."""
    user = factories.UserFactory()
    with capture_audit() as events, django_capture_on_commit_callbacks(execute=True):
        response = audited_admin_client.post(
            reverse("admin:core_user_delete", args=[user.pk]), {"post": "yes"}
        )
    assert response.status_code == 302
    [deletion] = find_events(events, "admin.user.delete")
    assert deletion["event"]["outcome"] == "success"
    assert deletion["user"]["target"]["id"] == str(user.pk)


def test_file_admin_change_is_audited(
    audited_admin_client, django_capture_on_commit_callbacks
):
    """Audit a file updated through the registered admin change form."""
    file = factories.FileFactory()
    url = reverse("admin:core_file_change", args=[file.pk])
    form_page = audited_admin_client.get(url)
    data = {"title": "Updated title", "filename": file.filename}
    for inline in form_page.context["inline_admin_formsets"]:
        management_form = inline.formset.management_form
        data.update(
            {
                management_form.add_prefix(field): value
                for field, value in management_form.initial.items()
            }
        )
    with capture_audit() as events, django_capture_on_commit_callbacks(execute=True):
        response = audited_admin_client.post(url, data)

    assert response.status_code == 302
    [update] = find_events(events, "admin.file.update")
    assert update["entity"]["target"]["id"] == str(file.pk)
    assert update["lasuite"]["details"]["changed_fields"] == ["title"]


def test_file_admin_bulk_action_is_audited(
    audited_admin_client, django_capture_on_commit_callbacks
):
    """Audit a bulk action dispatched by the file changelist."""
    file = factories.FileFactory()
    with (
        patch("core.admin.start_audio_extraction") as start_extraction,
        capture_audit() as events,
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = audited_admin_client.post(
            reverse("admin:core_file_changelist"),
            {
                "action": "start_audio_extraction",
                "_selected_action": str(file.pk),
                "index": 0,
            },
        )

    assert response.status_code == 302
    start_extraction.assert_called_once_with(file.pk)
    [action] = find_events(events, "admin.file.action")
    assert action["event"]["outcome"] == "success"
    assert action["lasuite"]["details"] == {
        "admin_action": "start_audio_extraction",
        "count": 1,
    }
