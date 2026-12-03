from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core.auth.revocation import revoke
from core.models import User


class Command(BaseCommand):
    help = "Revoke all access and refresh tokens for the named accounts."

    def add_arguments(self, parser):
        parser.add_argument("usernames", nargs="+", help="Usernames to revoke.")

    @transaction.atomic
    def handle(self, *args, **options):
        names = set(options["usernames"])
        users = list(
            User.objects.all().filter(username__in=names).order_by("pk")
            .values_list("pk", "username")
        )
        unknown = names.difference(name for _, name in users)
        if unknown:
            raise CommandError(f"Unknown user(s): {', '.join(sorted(unknown))}")
        for user_id, _ in users:
            revoke(user_id)
        for _, name in users:
            self.stdout.write(f"Revoked tokens of {name}")
