"""UserBusinessAccess write path: the service (core.services.uba_services) and the
createUserBusinessAccess / updateUserBusinessAccess / deleteUserBusinessAccess mutations.

The linked objects are core Officers, under a test link type registered on core.officer,
so that these tests do not depend on the health insurance derivation.
"""
import datetime
import json

from django.core.exceptions import ValidationError
from django.test import TestCase

from core.models import UserBusinessAccess
from core.models.openimis_graphql_test_case import BaseTestContext, openIMISGraphQLTestCase
from core.services.uba_services import (
    create_user_business_access,
    delete_user_business_accesses,
    resolve_business_object_pk,
    update_user_business_access,
)
from core.test_helpers import (
    create_test_interactive_user,
    create_test_officer,
    create_test_role_with_rights,
)
from core.uba_link_types import register_uba_link_type, unregister_uba_link_type

WRITE_LINK = "TEST_UBA_WRITE"
OTHER_WRITE_LINK = "TEST_UBA_WRITE_OTHER"
USER_ONLY_LINK = "TEST_UBA_WRITE_USER"


class WriteRegistryMixin:
    def register_write_link_types(self):
        register_uba_link_type(WRITE_LINK, "Writer", models=("core.officer",))
        register_uba_link_type(OTHER_WRITE_LINK, "Other writer", models=("core.officer",))
        register_uba_link_type(USER_ONLY_LINK, "On users only", models=("core.user",))
        for code in (WRITE_LINK, OTHER_WRITE_LINK, USER_ONLY_LINK):
            self.addCleanup(unregister_uba_link_type, code)


class UbaWriteServiceTest(WriteRegistryMixin, TestCase):
    def setUp(self):
        self.register_write_link_types()
        self.user = create_test_interactive_user(
            username="uba_write_target", roles=[], custom_props={"is_superuser": False})
        self.officer = create_test_officer(custom_props={"code": "UBAW01"})
        self.other_officer = create_test_officer(custom_props={"code": "UBAW02"})

    def create(self, **overrides):
        return create_user_business_access({
            "user_id": str(self.user.id),
            "link_type": WRITE_LINK,
            "business_object_model": "core.officer",
            "object_id": str(self.officer.uuid),
            **overrides,
        })

    def test_object_is_resolved_by_uuid_or_pk_and_stored_by_pk(self):
        self.assertEqual(self.officer.pk, resolve_business_object_pk("core.officer", self.officer.uuid))
        self.assertEqual(self.officer.pk, resolve_business_object_pk("core.officer", self.officer.pk))
        self.assertIsNone(resolve_business_object_pk("core.officer", "no-such-officer"))
        link = self.create()
        self.assertEqual(str(self.officer.pk), link.object_id)
        self.assertEqual("core.officer", link.model_label)
        self.assertTrue(link.active)
        self.assertTrue(UserBusinessAccess.has_access(
            self.user, [["core.officer", self.officer.uuid, [WRITE_LINK]]]))

    def test_user_by_interactive_user_uuid(self):
        link = self.create(user_id=str(self.user.i_user.uuid))
        self.assertEqual(self.user.id, link.user_id)

    def test_the_registry_is_enforced(self):
        with self.assertRaises(ValidationError):
            self.create(link_type="TEST_NOT_REGISTERED_AT_ALL")
        with self.assertRaises(ValidationError):
            # registered, but not on core.officer
            self.create(link_type=USER_ONLY_LINK)
        self.assertFalse(UserBusinessAccess.objects.filter(user=self.user).exists())

    def test_unknown_user_model_or_object_are_refused(self):
        for overrides in (
            {"user_id": "00000000-0000-0000-0000-000000000000"},
            {"business_object_model": "core.nosuchmodel"},
            {"object_id": "999999999"},
        ):
            with self.subTest(**overrides), self.assertRaises(ValidationError):
                self.create(**overrides)

    def test_an_active_duplicate_is_refused(self):
        self.create()
        with self.assertRaises(ValidationError):
            self.create(object_id=str(self.officer.pk))
        # another credential on the same object is another link
        self.create(link_type=OTHER_WRITE_LINK)

    def test_the_validity_window_is_checked(self):
        with self.assertRaises(ValidationError):
            self.create(
                date_valid_from=datetime.datetime(2030, 1, 2),
                date_valid_to=datetime.datetime(2030, 1, 1),
            )
        link = self.create(
            date_valid_from=datetime.datetime(2020, 1, 1),
            date_valid_to=datetime.datetime.now() - datetime.timedelta(days=1),
        )
        # stored, but it does not count
        self.assertTrue(UserBusinessAccess.objects.filter(pk=link.pk).exists())
        self.assertFalse(UserBusinessAccess.has_access(self.user, [["core.officer", self.officer.pk, []]]))

    def test_update_changes_only_what_is_sent(self):
        link = self.create()
        updated = update_user_business_access({"uuid": str(link.uuid), "link_type": OTHER_WRITE_LINK})
        self.assertEqual(OTHER_WRITE_LINK, updated.link_type)
        self.assertEqual(str(self.officer.pk), updated.object_id)

        updated = update_user_business_access({
            "uuid": str(link.uuid), "object_id": str(self.other_officer.uuid)})
        self.assertEqual(str(self.other_officer.pk), updated.object_id)
        self.assertEqual("core.officer", updated.model_label)

        updated = update_user_business_access({"uuid": str(link.uuid), "active": False})
        self.assertFalse(updated.active)
        self.assertIsNotNone(updated.date_deactivated)
        updated = update_user_business_access({"uuid": str(link.uuid), "active": True})
        self.assertTrue(updated.active)
        self.assertIsNone(updated.date_deactivated)

    def test_update_is_validated_against_the_registry(self):
        link = self.create()
        with self.assertRaises(ValidationError):
            update_user_business_access({"uuid": str(link.uuid), "link_type": USER_ONLY_LINK})
        link.refresh_from_db()
        self.assertEqual(WRITE_LINK, link.link_type)

    def test_delete_is_a_soft_delete(self):
        link = self.create()
        self.assertEqual([], delete_user_business_accesses([str(link.uuid)]))
        link.refresh_from_db()
        self.assertFalse(link.active)
        self.assertIsNotNone(link.date_deactivated)
        # history kept
        self.assertGreaterEqual(link.history.count(), 2)
        # deleting it again is not an error, an unknown uuid is
        self.assertEqual([], delete_user_business_accesses([str(link.uuid)]))
        failures = delete_user_business_accesses(["00000000-0000-0000-0000-000000000000"])
        self.assertEqual(1, len(failures))


class UbaWriteMutationTest(WriteRegistryMixin, openIMISGraphQLTestCase):
    """The three mutations, their rights (122502 / 122503 / 122504) and the registry check."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        role = create_test_role_with_rights(
            name="UBA write admin", rights=[122501, 122502, 122503, 122504])
        cls.admin = create_test_interactive_user(
            username="uba_write_admin", roles=[role.id], custom_props={"is_superuser": False})
        cls.admin_token = BaseTestContext(user=cls.admin).get_jwt()
        cls.nobody = create_test_interactive_user(
            username="uba_write_nobody", roles=[], custom_props={"is_superuser": False})
        cls.nobody_token = BaseTestContext(user=cls.nobody).get_jwt()
        cls.target = create_test_interactive_user(
            username="uba_write_target2", roles=[], custom_props={"is_superuser": False})

    def setUp(self):
        super().setUp()
        self.register_write_link_types()
        self.officer = create_test_officer(custom_props={"code": "UBAWM1"})

    def mutate(self, name, input_fields, token):
        response = self.query(
            f"""
            mutation {{
              {name}(input: {{ {input_fields} }}) {{ internalId clientMutationId }}
            }}
            """,
            headers={"HTTP_AUTHORIZATION": f"Bearer {token}"},
        )
        content = json.loads(response.content)
        self.assertNotIn("errors", content, content)
        return content["data"][name]["internalId"]

    def create_input(self, link_type=WRITE_LINK, extra=""):
        return (
            f'userId: "{self.target.id}", linkType: "{link_type}", '
            f'businessObjectModel: "core.officer", objectId: "{self.officer.uuid}" {extra}'
        )

    def links(self):
        return UserBusinessAccess.objects.filter(user=self.target)

    def test_create_update_delete(self):
        internal_id = self.mutate(
            "createUserBusinessAccess",
            self.create_input(extra=', dateValidFrom: "2020-01-01", dateValidTo: "2099-12-31"'),
            self.admin_token,
        )
        self.assert_mutation_success(internal_id, self.admin_token)
        link = self.links().get()
        self.assertEqual(WRITE_LINK, link.link_type)
        self.assertEqual(str(self.officer.pk), link.object_id)
        self.assertEqual(datetime.datetime(2020, 1, 1), link.date_valid_from)
        # the end date is inclusive
        self.assertEqual(datetime.date(2099, 12, 31), link.date_valid_to.date())
        self.assertEqual(23, link.date_valid_to.hour)

        internal_id = self.mutate(
            "updateUserBusinessAccess",
            f'uuid: "{link.uuid}", linkType: "{OTHER_WRITE_LINK}"',
            self.admin_token,
        )
        self.assert_mutation_success(internal_id, self.admin_token)
        link.refresh_from_db()
        self.assertEqual(OTHER_WRITE_LINK, link.link_type)
        # not sent, so not cleared
        self.assertIsNotNone(link.date_valid_to)

        internal_id = self.mutate(
            "updateUserBusinessAccess", f'uuid: "{link.uuid}", dateValidTo: null', self.admin_token)
        self.assert_mutation_success(internal_id, self.admin_token)
        link.refresh_from_db()
        # sent as null: cleared
        self.assertIsNone(link.date_valid_to)
        self.assertEqual(OTHER_WRITE_LINK, link.link_type)

        internal_id = self.mutate(
            "deleteUserBusinessAccess", f'uuids: ["{link.uuid}"]', self.admin_token)
        self.assert_mutation_success(internal_id, self.admin_token)
        link.refresh_from_db()
        self.assertFalse(link.active)

    def test_an_unregistered_link_type_fails_the_mutation(self):
        internal_id = self.mutate(
            "createUserBusinessAccess", self.create_input(link_type=USER_ONLY_LINK), self.admin_token)
        self.assert_mutation_error(
            internal_id, self.admin_token, "core.mutation.failed_to_create_user_business_access")
        self.assertFalse(self.links().exists())

    def test_each_mutation_needs_its_right(self):
        internal_id = self.mutate("createUserBusinessAccess", self.create_input(), self.nobody_token)
        self.assert_mutation_error(
            internal_id, self.nobody_token, "core.mutation.failed_to_create_user_business_access")
        self.assertFalse(self.links().exists())

        link = create_user_business_access({
            "user_id": str(self.target.id),
            "link_type": WRITE_LINK,
            "business_object_model": "core.officer",
            "object_id": str(self.officer.pk),
        })
        internal_id = self.mutate(
            "updateUserBusinessAccess", f'uuid: "{link.uuid}", active: false', self.nobody_token)
        self.assert_mutation_error(
            internal_id, self.nobody_token, "core.mutation.failed_to_update_user_business_access")
        internal_id = self.mutate(
            "deleteUserBusinessAccess", f'uuids: ["{link.uuid}"]', self.nobody_token)
        node = self._get_mutation_log_node(internal_id, self.nobody_token)
        self.assertIsNotNone(node["error"])
        link.refresh_from_db()
        self.assertTrue(link.active)
        self.assertEqual(WRITE_LINK, link.link_type)

    def test_anonymous_is_refused_before_any_log(self):
        response = self.query(
            f"""
            mutation {{
              createUserBusinessAccess(input: {{ {self.create_input()} }}) {{ internalId }}
            }}
            """
        )
        self.assert_unauthenticated(response)
