from django.contrib.auth.models import Group, Permission
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from users.roles import ROLE_PERMISSIONS


class Command(BaseCommand):
    help = "Create the roles and make each hold exactly its listed permissions."

    @transaction.atomic
    def handle(self, *args, **options):
        for role, names in ROLE_PERMISSIONS.items():
            group, _ = Group.objects.get_or_create(name=role)
            # set() adds what is missing and removes what is extra. It does not
            # touch which users hold the role.
            group.permissions.set([self._permission(name) for name in names])
            self.stdout.write(f"{role}: {len(names)} permissions")

    def _permission(self, name: str) -> Permission:
        app_label, codename = name.split(".")
        try:
            return Permission.objects.get(
                content_type__app_label=app_label, codename=codename
            )
        except Permission.DoesNotExist:
            raise CommandError(f"Unknown permission: {name}") from None
