"""The health insurance credentials: the CLAIM_ADMIN / ENROLMENT link types core registers,
and the derivation of the claim admin's health facility and the officer's villages from
the links written through core.services.uba_services.
"""
from django.apps import apps as django_apps
from django.test import TestCase

from core.apps import (
    CLAIM_ADMIN_UBA_LINK_TYPE,
    ENROLMENT_UBA_LINK_TYPE,
    HEALTH_FACILITY_MODEL,
    VILLAGE_MODEL,
)
from core.models import ClaimAdmin, Officer, UserRole
from core.services.uba_services import (
    create_user_business_access,
    delete_user_business_accesses,
    update_user_business_access,
)
from core.test_helpers import create_test_interactive_user, create_test_officer
from core.uba_link_types import get_location_aware_uba_link_types, get_uba_link_type, is_valid_for


class HealthInsuranceLinkTypesTest(TestCase):
    def test_constants(self):
        self.assertEqual("CLAIM_ADMIN", CLAIM_ADMIN_UBA_LINK_TYPE)
        self.assertEqual("ENROLMENT", ENROLMENT_UBA_LINK_TYPE)
        self.assertEqual("location.healthfacility", HEALTH_FACILITY_MODEL)
        self.assertEqual("location.location", VILLAGE_MODEL)

    def test_registered_with_location_installed(self):
        self.assertTrue(django_apps.is_installed("location"))
        claim_admin = get_uba_link_type(CLAIM_ADMIN_UBA_LINK_TYPE)
        self.assertEqual(("location.healthfacility",), claim_admin.models)
        self.assertEqual({"location_field": "location"}, claim_admin.params)
        self.assertEqual("Claim administrator of the health facility", claim_admin.label)
        enrolment = get_uba_link_type(ENROLMENT_UBA_LINK_TYPE)
        self.assertEqual(("location.location",), enrolment.models)
        self.assertEqual({"location_type": "V"}, enrolment.params)
        self.assertEqual("Enrolment officer of the village", enrolment.label)

    def test_validity_and_location_awareness(self):
        self.assertTrue(is_valid_for(CLAIM_ADMIN_UBA_LINK_TYPE, HEALTH_FACILITY_MODEL))
        self.assertFalse(is_valid_for(CLAIM_ADMIN_UBA_LINK_TYPE, VILLAGE_MODEL))
        self.assertTrue(is_valid_for(ENROLMENT_UBA_LINK_TYPE, VILLAGE_MODEL))
        aware = [t.code for t in get_location_aware_uba_link_types()]
        self.assertIn(CLAIM_ADMIN_UBA_LINK_TYPE, aware)
        self.assertIn(ENROLMENT_UBA_LINK_TYPE, aware)

    def test_registration_is_skipped_without_location(self):
        from unittest.mock import patch

        from core.apps import CoreConfig

        with patch("core.uba_link_types._REGISTRY", {}) as registry, \
                patch.object(django_apps, "is_installed", return_value=False):
            CoreConfig._register_uba_link_types()
            self.assertEqual({}, registry)


class DerivationTestMixin:
    def setUp(self):
        from location.test_helpers import create_test_health_facility, create_test_village

        super().setUp()
        self.user = create_test_interactive_user(
            username="uba_derive_user", roles=[], custom_props={"is_superuser": False})
        self.village = create_test_village({"code": "UBADV1"})
        self.other_village = create_test_village({"code": "UBADV2"})
        self.hf = create_test_health_facility("UBADHF1", self.village.parent.parent.id)
        self.other_hf = create_test_health_facility("UBADHF2", self.village.parent.parent.id)

    def link(self, link_type, model, obj):
        return create_user_business_access({
            "user_id": str(self.user.id),
            "link_type": link_type,
            "business_object_model": model,
            "object_id": str(obj.uuid),
        })

    def reload_user(self):
        from core.models import User

        return User.objects.all().filter(id=self.user.id).first()


class ClaimAdminDerivationTest(DerivationTestMixin, TestCase):
    def test_first_link_creates_the_claim_admin_without_any_role(self):
        roles_before = UserRole.objects.filter(user=self.user.i_user).count()
        self.link(CLAIM_ADMIN_UBA_LINK_TYPE, HEALTH_FACILITY_MODEL, self.hf)
        user = self.reload_user()
        self.assertIsNotNone(user.claim_admin)
        self.assertEqual(self.hf.id, user.claim_admin.health_facility_id)
        self.assertEqual(user.username, user.claim_admin.code)
        self.assertTrue(user.claim_admin.has_login)
        self.assertEqual(roles_before, UserRole.objects.filter(user=self.user.i_user).count())

    def test_existing_claim_admin_follows_the_links(self):
        self.link(CLAIM_ADMIN_UBA_LINK_TYPE, HEALTH_FACILITY_MODEL, self.hf)
        second = self.link(CLAIM_ADMIN_UBA_LINK_TYPE, HEALTH_FACILITY_MODEL, self.other_hf)
        claim_admin = self.reload_user().claim_admin
        # still linked: kept
        self.assertEqual(self.hf.id, claim_admin.health_facility_id)

        first = self.reload_user().business_accesses.get(object_id=str(self.hf.id))
        delete_user_business_accesses([str(first.uuid)])
        claim_admin = self.reload_user().claim_admin
        self.assertEqual(self.other_hf.id, claim_admin.health_facility_id)
        # the previous version is in the history
        self.assertTrue(ClaimAdmin.objects.filter(
            legacy_id=claim_admin.id, health_facility_id=self.hf.id).exists())

        # the last link gone: nothing to derive, the claim admin is left as it is
        delete_user_business_accesses([str(second.uuid)])
        claim_admin = self.reload_user().claim_admin
        self.assertIsNotNone(claim_admin)
        self.assertEqual(self.other_hf.id, claim_admin.health_facility_id)

    def test_update_moves_the_claim_admin(self):
        link = self.link(CLAIM_ADMIN_UBA_LINK_TYPE, HEALTH_FACILITY_MODEL, self.hf)
        update_user_business_access({"uuid": str(link.uuid), "object_id": str(self.other_hf.uuid)})
        self.assertEqual(self.other_hf.id, self.reload_user().claim_admin.health_facility_id)

    def test_a_live_claim_admin_with_the_username_is_reused(self):
        existing = ClaimAdmin.objects.create(
            code=self.user.username, last_name="Existing", other_names="CA",
            health_facility=self.other_hf, has_login=True, audit_user_id=-1)
        self.link(CLAIM_ADMIN_UBA_LINK_TYPE, HEALTH_FACILITY_MODEL, self.hf)
        user = self.reload_user()
        self.assertEqual(existing.id, user.claim_admin_id)
        self.assertEqual(self.hf.id, user.claim_admin.health_facility_id)
        self.assertEqual(1, ClaimAdmin.objects.filter(
            code=self.user.username, validity_to__isnull=True).count())

    def test_other_link_types_do_not_touch_the_claim_admin(self):
        self.link(ENROLMENT_UBA_LINK_TYPE, VILLAGE_MODEL, self.village)
        self.assertIsNone(self.reload_user().claim_admin)


class OfficerVillageDerivationTest(DerivationTestMixin, TestCase):
    def villages(self, officer):
        from location.models import OfficerVillage

        return set(OfficerVillage.objects.filter(
            officer=officer, validity_to__isnull=True).values_list("location_id", flat=True))

    def test_first_link_creates_the_officer_in_the_district(self):
        roles_before = UserRole.objects.filter(user=self.user.i_user).count()
        self.link(ENROLMENT_UBA_LINK_TYPE, VILLAGE_MODEL, self.village)
        officer = self.reload_user().officer
        self.assertIsNotNone(officer)
        self.assertEqual(self.user.username, officer.code)
        # the officer's own location is a district, as in the officer form
        self.assertEqual(self.village.parent.parent.id, officer.location_id)
        self.assertEqual({self.village.id}, self.villages(officer))
        self.assertEqual(roles_before, UserRole.objects.filter(user=self.user.i_user).count())

    def test_villages_follow_the_links(self):
        officer = create_test_officer(custom_props={"code": "UBADOFF1"})
        stale_village = self.other_village
        from location.models import OfficerVillage

        OfficerVillage.objects.create(officer=officer, location=stale_village, audit_user_id=-1)
        user = self.reload_user()
        user.officer = officer
        user.save()

        first = self.link(ENROLMENT_UBA_LINK_TYPE, VILLAGE_MODEL, self.village)
        self.assertEqual({self.village.id}, self.villages(officer))
        # the officer itself is not replaced, nor moved
        self.assertEqual(officer.id, self.reload_user().officer_id)
        self.assertEqual(1, Officer.objects.filter(code="UBADOFF1", validity_to__isnull=True).count())

        self.link(ENROLMENT_UBA_LINK_TYPE, VILLAGE_MODEL, self.other_village)
        self.assertEqual({self.village.id, self.other_village.id}, self.villages(officer))

        delete_user_business_accesses([str(first.uuid)])
        self.assertEqual({self.other_village.id}, self.villages(officer))

    def test_an_inactive_link_does_not_count(self):
        link = self.link(ENROLMENT_UBA_LINK_TYPE, VILLAGE_MODEL, self.village)
        self.link(ENROLMENT_UBA_LINK_TYPE, VILLAGE_MODEL, self.other_village)
        officer = self.reload_user().officer
        update_user_business_access({"uuid": str(link.uuid), "active": False})
        self.assertEqual({self.other_village.id}, self.villages(officer))
