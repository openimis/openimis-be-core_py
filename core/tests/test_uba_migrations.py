"""The UBA schema migration 0042_uba_schema: duplicate role rights expired, then a unique
constraint on the valid (role, right_id, uba) rows; link_type widened to 64. The migration
functions are called with the live app registry, as test_uba does for 0043.
"""
import importlib

from django.apps import apps as django_apps
from django.db import IntegrityError, connection, transaction
from django.test import TestCase

from core.models import RoleRight, UserBusinessAccess
from core.test_helpers import create_test_role_with_rights

schema_migration = importlib.import_module("core.migrations.0042_uba_schema")

CONSTRAINT = "rolerigh_unique_valid_role_right_uba"


class RoleRightUniquenessTest(TestCase):
    def test_a_second_valid_row_for_the_same_bag_is_refused(self):
        role = create_test_role_with_rights(name="UBA unique role", rights=[101101], uba_rights=[101101])
        with self.assertRaises(IntegrityError), transaction.atomic():
            RoleRight.objects.create(role=role, right_id=101101, uba=False, audit_user_id=-1)
        # history rows are not concerned
        RoleRight.objects.create(
            role=role, right_id=101101, uba=False, audit_user_id=-1,
            validity_to="2020-01-01")

    def test_duplicates_are_expired_keeping_the_oldest(self):
        if connection.vendor != "postgresql":
            self.skipTest("DDL in a test transaction is only rolled back on PostgreSQL")
        role = create_test_role_with_rights(name="UBA dedup role", rights=[101101, 101102])
        kept = RoleRight.objects.get(role=role, right_id=101101)
        with connection.cursor() as cursor:
            # an existing database from before the constraint
            cursor.execute(f'DROP INDEX IF EXISTS "{CONSTRAINT}"')
        for _ in range(2):
            RoleRight.objects.create(role=role, right_id=101101, uba=False, audit_user_id=-1)
        # the same right in the other bag is not a duplicate
        RoleRight.objects.create(role=role, right_id=101101, uba=True, audit_user_id=-1)

        schema_migration.expire_duplicate_valid_role_rights(django_apps, None)

        valid = RoleRight.objects.filter(role=role, validity_to__isnull=True)
        self.assertEqual(
            [(101101, False), (101101, True), (101102, False)],
            sorted(valid.values_list("right_id", "uba")),
        )
        self.assertEqual(kept.id, valid.get(right_id=101101, uba=False).id)
        self.assertEqual(2, RoleRight.objects.filter(
            role=role, right_id=101101, uba=False, validity_to__isnull=False).count())
        # idempotent
        schema_migration.expire_duplicate_valid_role_rights(django_apps, None)
        self.assertEqual(3, valid.count())

    def test_link_type_holds_64_characters(self):
        self.assertEqual(64, UserBusinessAccess._meta.get_field("link_type").max_length)
        history = UserBusinessAccess.history.model
        self.assertEqual(64, history._meta.get_field("link_type").max_length)
