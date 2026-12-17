"""The UBA migrations: 0042_uba_schema (duplicate role rights expired, then a unique
constraint on the valid (role, right_id, uba) rows; link_type widened to 64) and
0043_uba_data (CLAIM_ADMIN / ENROLMENT backfill). The migration functions are called with
the live app registry, as test_uba does for the rights grant of 0043.
"""
import importlib

from django.apps import apps as django_apps
from django.contrib.contenttypes.models import ContentType
from django.db import IntegrityError, connection, transaction
from django.test import TestCase

from core.models import RoleRight, UserBusinessAccess
from core.test_helpers import (
    create_test_interactive_user,
    create_test_officer,
    create_test_role_with_rights,
)

schema_migration = importlib.import_module("core.migrations.0042_uba_schema")
data_migration = importlib.import_module("core.migrations.0043_uba_data")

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


class HealthInsuranceBackfillTest(TestCase):
    def setUp(self):
        from location.test_helpers import create_test_health_facility, create_test_village
        from location.models import OfficerVillage

        self.village = create_test_village({"code": "UBABV1"})
        self.other_village = create_test_village({"code": "UBABV2"})
        district_id = self.village.parent.parent.id
        self.hf = create_test_health_facility("UBABHF1", district_id)
        self.i_user_hf = create_test_health_facility("UBABHF2", district_id)

        from core.test_helpers import create_test_claim_admin

        self.claim_admin_user = create_test_interactive_user(
            username="uba_backfill_ca", roles=[], custom_props={"is_superuser": False})
        self.claim_admin_user.claim_admin = create_test_claim_admin(
            custom_props={"code": "UBABCA1", "health_facility": self.hf})
        self.claim_admin_user.save()

        self.hf_user = create_test_interactive_user(
            username="uba_backfill_hf", roles=[], custom_props={"is_superuser": False})
        i_user = self.hf_user.i_user
        i_user.health_facility_id = self.i_user_hf.id
        i_user.save()

        self.officer_user = create_test_interactive_user(
            username="uba_backfill_eo", roles=[], custom_props={"is_superuser": False})
        officer = create_test_officer(custom_props={"code": "UBABEO1"})
        for village in (self.village, self.other_village):
            OfficerVillage.objects.create(officer=officer, location=village, audit_user_id=-1)
        # an expired village is not backfilled
        OfficerVillage.objects.create(
            officer=officer, location=create_test_village({"code": "UBABV3"}),
            audit_user_id=-1, validity_to="2020-01-01")
        self.officer_user.officer = officer
        self.officer_user.save()

        self.users = [self.claim_admin_user, self.hf_user, self.officer_user]

    def links(self, link_type):
        return sorted(
            UserBusinessAccess.objects.filter(
                user__in=self.users, link_type=link_type, active=True
            ).values_list("user__username", "content_type__model", "object_id")
        )

    def run_backfill(self):
        data_migration.backfill_claim_admin_links(django_apps, None)
        data_migration.backfill_enrolment_links(django_apps, None)

    def test_links_are_seeded_from_the_dedicated_tables_once(self):
        UserBusinessAccess.objects.filter(user__in=self.users).delete()
        self.run_backfill()
        self.run_backfill()
        self.assertEqual([
            ("uba_backfill_ca", "healthfacility", str(self.hf.id)),
            ("uba_backfill_hf", "healthfacility", str(self.i_user_hf.id)),
        ], self.links("CLAIM_ADMIN"))
        self.assertEqual([
            ("uba_backfill_eo", "location", str(self.village.id)),
            ("uba_backfill_eo", "location", str(self.other_village.id)),
        ], sorted(self.links("ENROLMENT")))
        hf_type = ContentType.objects.get_by_natural_key("location", "healthfacility")
        self.assertTrue(UserBusinessAccess.has_access(
            self.claim_admin_user, [["location.healthfacility", self.hf.uuid, ["CLAIM_ADMIN"]]]))
        self.assertEqual(1, UserBusinessAccess.objects.filter(
            user=self.claim_admin_user, content_type=hf_type).count())

    def test_a_link_already_there_is_kept(self):
        UserBusinessAccess.objects.filter(user__in=self.users).delete()
        hf_type = ContentType.objects.get_by_natural_key("location", "healthfacility")
        existing = UserBusinessAccess.objects.create(
            user=self.claim_admin_user, link_type="CLAIM_ADMIN",
            content_type=hf_type, object_id=str(self.hf.id))
        self.run_backfill()
        self.assertEqual([existing.id], list(UserBusinessAccess.objects.filter(
            user=self.claim_admin_user, link_type="CLAIM_ADMIN").values_list("id", flat=True)))
