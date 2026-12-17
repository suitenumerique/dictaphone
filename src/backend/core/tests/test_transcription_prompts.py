"""Verify prompt lookup precedence and constraints on prompt configuration."""

from django.db import IntegrityError, transaction

import pytest

from core import factories
from core.models import TranscriptionPrompt, TranscriptionPromptAssignment

pytestmark = pytest.mark.django_db


def test_prompt_resolution():
    """Prefer a user assignment, then the exact email domain, then the default."""
    user = factories.UserFactory(email="speaker@Example.org")
    assert TranscriptionPrompt.resolve(user) is None

    default = TranscriptionPrompt.objects.create(
        name="Default", text="Default prompt", is_default=True
    )
    domain_prompt = TranscriptionPrompt.objects.create(
        name="Domain", text="Domain prompt"
    )
    user_prompt = TranscriptionPrompt.objects.create(name="User", text="User prompt")
    TranscriptionPromptAssignment.objects.create(
        domain="EXAMPLE.org.", prompt=domain_prompt
    )
    assignment = TranscriptionPromptAssignment.objects.create(
        user=user, prompt=user_prompt
    )

    assert TranscriptionPrompt.resolve(user) == user_prompt.text
    assert TranscriptionPrompt.resolve(None) == default.text
    assert (
        TranscriptionPrompt.resolve(factories.UserFactory(email=None)) == default.text
    )
    assert (
        TranscriptionPrompt.resolve(factories.UserFactory(email="user@sub.example.org"))
        == default.text
    )
    assignment.delete()
    assert TranscriptionPrompt.resolve(user) == domain_prompt.text
    domain_prompt.delete()
    assert TranscriptionPrompt.resolve(user) == default.text


def test_prompt_constraints():
    """Enforce uniqueness and the target requirement without model validation."""
    user = factories.UserFactory()
    default = TranscriptionPrompt.objects.create(
        name="Default", text="Default prompt", is_default=True
    )
    prompt = TranscriptionPrompt.objects.create(name="Other", text="Other prompt")
    with pytest.raises(IntegrityError), transaction.atomic():
        TranscriptionPrompt.objects.filter(pk=prompt.pk).update(is_default=True)

    TranscriptionPromptAssignment.objects.create(user=user, prompt=default)
    TranscriptionPromptAssignment.objects.create(domain="example.org", prompt=default)
    for target in (
        {},
        {"user": user, "domain": "other.example.org"},
        {"user": user},
        {"domain": "example.org"},
        {"domain": ""},
    ):
        with pytest.raises(IntegrityError), transaction.atomic():
            TranscriptionPromptAssignment.objects.bulk_create(
                [TranscriptionPromptAssignment(prompt=prompt, **target)]
            )
