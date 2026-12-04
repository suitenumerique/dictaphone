"""Management user to create a superuser."""

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import CommandError

from lasuite.future.logging.audit.management import AuditedCommand

UserModel = get_user_model()


class Command(AuditedCommand):
    """Management command to create a superuser from and email and password."""

    help = "Create a superuser with an email and a password"

    def add_arguments(self, parser):
        """Define required arguments "email" and "password"."""
        parser.add_argument(
            "--email",
            help=("Email for the user."),
        )
        parser.add_argument(
            "--password",
            required=True,
            help="Password for the user.",
        )

    def handle(self, *args, **options):
        """
        Given an email and a password, create a superuser or upgrade the existing
        user to superuser status.
        """
        email = options.get("email")
        try:
            user = UserModel.objects.get(admin_email=email)
        except UserModel.DoesNotExist:
            user = UserModel(admin_email=email)
            message = "Superuser created successfully."
            change = "created"
        else:
            if user.is_superuser and user.is_staff:
                message = "Superuser already exists."
                change = "password_reset"
            else:
                message = "User already existed and was upgraded to superuser."
                change = "promoted"

        try:
            validate_password(options["password"], user=user)
        except ValidationError as error:
            raise CommandError("; ".join(error.messages)) from error

        user.is_superuser = True
        user.is_staff = True
        user.set_password(options["password"])
        user.save()
        details = {"account_change": change, "user_target": {"id": str(user.pk)}}
        self.audit_details.update(details)
        self.audit_event("user.superuser.change", after_commit=True, **details)

        self.stdout.write(self.style.SUCCESS(message))
