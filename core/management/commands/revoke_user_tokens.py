from django.core.management.base import BaseCommand, CommandError

from core.models import User
from core.token_revocation import revoke_user_tokens


class Command(BaseCommand):
    help = (
        "Revoke every access token issued so far to the given users, e.g. after "
        "a suspected compromise. They have to log in again; new logins work."
    )

    def add_arguments(self, parser):
        parser.add_argument("usernames", nargs="+", help="Usernames to revoke.")

    def handle(self, *args, **options):
        unknown = [
            name
            for name in options["usernames"]
            if not User.objects.filter(username=name).exists()
        ]
        if unknown:
            raise CommandError(f"Unknown user(s): {', '.join(unknown)}")
        for name in options["usernames"]:
            revoke_user_tokens(name)
            self.stdout.write(f"Revoked access tokens of {name}")
