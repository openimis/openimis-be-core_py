"""The health insurance credentials core registers: CLAIM_ADMIN on a health facility and
ENROLMENT on a village.
"""
from django.apps import apps as django_apps
from django.test import TestCase

from core.apps import (
    CLAIM_ADMIN_UBA_LINK_TYPE,
    ENROLMENT_UBA_LINK_TYPE,
    HEALTH_FACILITY_MODEL,
    VILLAGE_MODEL,
)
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

