"""UserBusinessAccess (UBA): the RoleRight.uba bag, the link-type registry, the UBA
branch of has_perms, the row filters and the GraphQL read side.

The business objects are core models (Officer, with an integer key and a uuid, and
core.User, with a uuid key) so that the tests do not depend on another module.
"""
import datetime
import json
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps as django_apps
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TestCase

from core.apps import CoreConfig
from core.models import Officer, RoleRight, User, UserBusinessAccess, UserRole
from core.models.openimis_graphql_test_case import openIMISGraphQLTestCase, BaseTestContext
from core.schema import Query, update_or_create_role
from core.test_helpers import (
    create_test_interactive_user,
    create_test_officer,
    create_test_role_with_rights,
    create_test_user_business_access,
)
from core.uba_filters import (
    build_uba_filter_query,
    business_access_object_ids,
    has_business_access_links,
    has_perms_somewhere,
)
from core.uba_link_types import (
    get_location_aware_uba_link_types,
    get_uba_link_types,
    is_valid_for,
    register_uba_link_type,
    uba_link_type_choices,
    unregister_uba_link_type,
)

# a right the role carries globally, and one it only carries through a UBA link
GLOBAL_RIGHT = "101101"
UBA_RIGHT = "111002"
OTHER_RIGHT = "111001"

# credentials a user may act under on a business object; they are not openIMIS roles
LINK = "TEST_ACCOUNTANT"
OTHER_LINK = "TEST_CLAIM_ADMIN"
USER_LINK = "TEST_DELEGATE"
UNREGISTERED_LINK = "TEST_NOT_REGISTERED"


def _yesterday():
    return datetime.datetime.now() - datetime.timedelta(days=1)


def _tomorrow():
    return datetime.datetime.now() + datetime.timedelta(days=1)


class RegistryMixin:
    def register_link_types(self):
        register_uba_link_type(LINK, "Accountant", models=("core.officer",))
        register_uba_link_type(OTHER_LINK, "Claim admin", models=("core.officer",))
        register_uba_link_type(USER_LINK, "Delegate", models=("core.user",))
        for code in (LINK, OTHER_LINK, USER_LINK):
            self.addCleanup(unregister_uba_link_type, code)


class UbaLinkTypeRegistryTest(RegistryMixin, TestCase):
    def setUp(self):
        self.register_link_types()

    def test_registered_types_are_listed_sorted(self):
        codes = [t.code for t in get_uba_link_types()]
        self.assertEqual(sorted(codes), codes)
        self.assertTrue({LINK, OTHER_LINK, USER_LINK} <= set(codes))

    def test_types_can_be_restricted_to_one_model(self):
        codes = [t.code for t in get_uba_link_types("core.officer")]
        self.assertIn(LINK, codes)
        self.assertNotIn(USER_LINK, codes)

    def test_validity_for_a_model(self):
        self.assertTrue(is_valid_for(LINK, "core.officer"))
        self.assertTrue(is_valid_for(LINK))
        self.assertFalse(is_valid_for(LINK, "core.user"))
        self.assertFalse(is_valid_for(UNREGISTERED_LINK))

    def test_a_type_without_models_is_usable_everywhere(self):
        register_uba_link_type("TEST_ANYWHERE", "Anywhere")
        self.addCleanup(unregister_uba_link_type, "TEST_ANYWHERE")
        self.assertTrue(is_valid_for("TEST_ANYWHERE", "core.user"))

    def test_choices_for_the_admin_picker(self):
        self.assertIn((LINK, "Accountant"), uba_link_type_choices("core.officer"))

    def test_bad_codes_are_refused(self):
        for code in ("", "   ", "X" * 37, "core.view_user", "101101"):
            with self.subTest(code=code), self.assertRaises(ValueError):
                register_uba_link_type(code)

    def test_location_params_are_an_open_bag(self):
        register_uba_link_type(
            "TEST_VILLAGE", models=("location.location",),
            params={"location_type": "V", "include_descendants": True, "something_else": 1})
        self.addCleanup(unregister_uba_link_type, "TEST_VILLAGE")
        aware = [t.code for t in get_location_aware_uba_link_types()]
        self.assertIn("TEST_VILLAGE", aware)
        self.assertNotIn(LINK, aware)
        self.assertEqual([], get_location_aware_uba_link_types(None))

    def test_model_validation_refuses_an_unregistered_or_misplaced_type(self):
        user = create_test_interactive_user(username="uba_reg_user")
        officer = create_test_officer(custom_props={"code": "UBAREG1"})
        ok = UserBusinessAccess(user=user, link_type=LINK, object_id=str(officer.pk))
        ok.content_type_id = UserBusinessAccess._meta.get_field("content_type").related_model \
            .objects.get_for_model(Officer).id
        ok.clean()
        for link_type in (UNREGISTERED_LINK, USER_LINK):
            bad = UserBusinessAccess(
                user=user, link_type=link_type, object_id=str(officer.pk),
                content_type_id=ok.content_type_id)
            with self.subTest(link_type=link_type), self.assertRaises(ValidationError):
                bad.clean()


class UbaPermissionTest(RegistryMixin, TestCase):
    """RoleRight.uba and the UBA branch of User.has_perms."""

    def setUp(self):
        cache.clear()
        self.register_link_types()
        self.officer = create_test_officer(custom_props={"code": "UBAOFF1"})
        self.other_officer = create_test_officer(custom_props={"code": "UBAOFF2"})
        self.role = create_test_role_with_rights(
            name="UBA test role", rights=[GLOBAL_RIGHT], uba_rights=[UBA_RIGHT])
        self.user = create_test_interactive_user(
            username="ubatestuser", roles=[self.role.id], custom_props={"is_superuser": False})
        self.business_map = ["core.officer", self.officer.uuid]

    def tearDown(self):
        cache.clear()

    def grant(self, business_object=None, link_type=LINK, **custom_props):
        return create_test_user_business_access(
            self.user, business_object or self.officer, link_type, custom_props=custom_props)

    # --- the two bags ---------------------------------------------------------

    def test_rights_bags(self):
        self.assertEqual([int(GLOBAL_RIGHT)], self.user.i_user.rights)
        self.assertEqual([int(UBA_RIGHT)], self.user.i_user.uba_rights)

    def test_global_right_granted_without_business_map(self):
        self.assertTrue(self.user.has_perms([GLOBAL_RIGHT]))

    def test_uba_right_is_not_in_the_global_bag(self):
        self.assertFalse(self.user.has_perms([UBA_RIGHT]))
        self.assertFalse(self.user.has_perm(UBA_RIGHT))

    def test_the_current_user_payload_carries_both_bags(self):
        from core.serializers import InteractiveUserSerializer

        data = InteractiveUserSerializer(self.user.i_user).data
        self.assertEqual([int(GLOBAL_RIGHT)], list(data["rights"]))
        self.assertEqual([int(UBA_RIGHT)], list(data["uba_rights"]))

    def test_same_right_in_both_bags_is_granted_globally(self):
        RoleRight.objects.create(role=self.role, right_id=int(UBA_RIGHT), uba=False, audit_user_id=-1)
        cache.clear()
        self.assertTrue(self.user.has_perms([UBA_RIGHT]))

    # --- links ----------------------------------------------------------------

    def test_uba_right_denied_without_a_link(self):
        self.assertFalse(self.user.has_perms([UBA_RIGHT], access_requirements=self.business_map))

    def test_uba_right_granted_on_the_linked_object(self):
        self.grant()
        self.assertTrue(self.user.has_perms([UBA_RIGHT], access_requirements=self.business_map))

    def test_uba_right_denied_on_another_object(self):
        self.grant()
        self.assertFalse(self.user.has_perms(
            [UBA_RIGHT], access_requirements=["core.officer", self.other_officer.uuid]))

    def test_business_map_accepts_the_primary_key_too(self):
        self.grant()
        self.assertTrue(self.user.has_perms(
            [UBA_RIGHT], access_requirements=["core.officer", self.officer.id]))

    def test_business_map_on_a_uuid_keyed_model(self):
        target = create_test_interactive_user(username="uba_delegated_to")
        self.grant(target, USER_LINK)
        self.assertTrue(self.user.has_perms(
            [UBA_RIGHT], access_requirements=["core.user", target.id, USER_LINK]))

    def test_business_map_demanding_the_matching_link_type(self):
        self.grant(link_type=LINK)
        self.assertTrue(self.user.has_perms(
            [UBA_RIGHT], access_requirements=["core.officer", self.officer.uuid, LINK]))
        self.assertFalse(self.user.has_perms(
            [UBA_RIGHT], access_requirements=["core.officer", self.officer.uuid, OTHER_LINK]))

    def test_business_map_accepting_any_of_several_link_types(self):
        self.grant(link_type=OTHER_LINK)
        self.assertTrue(self.user.has_perms(
            [UBA_RIGHT], access_requirements=["core.officer", self.officer.uuid, [LINK, OTHER_LINK]]))

    def test_business_map_without_link_type_accepts_any_credential(self):
        self.grant(link_type=OTHER_LINK)
        self.assertTrue(self.user.has_perms([UBA_RIGHT], access_requirements=self.business_map))

    def test_business_map_without_model_uses_the_registry(self):
        self.grant(link_type=LINK)
        self.assertTrue(self.user.has_perms(
            [UBA_RIGHT], access_requirements=[None, self.officer.uuid, LINK]))
        self.assertFalse(self.user.has_perms(
            [UBA_RIGHT], access_requirements=[None, self.other_officer.uuid, LINK]))

    def test_unregistered_link_type_in_the_map_grants_nothing(self):
        self.grant()
        self.assertFalse(self.user.has_perms(
            [UBA_RIGHT], access_requirements=["core.officer", self.officer.uuid, UNREGISTERED_LINK]))

    def test_several_business_maps(self):
        self.grant(self.other_officer)
        self.assertTrue(self.user.has_perms([UBA_RIGHT], access_requirements=[
            ["core.officer", self.officer.uuid],
            ["core.officer", self.other_officer.uuid],
        ]))

    def test_right_in_neither_bag_is_never_granted(self):
        self.grant()
        self.assertFalse(self.user.has_perms([OTHER_RIGHT], access_requirements=self.business_map))

    def test_and_evaluation_needs_every_right(self):
        self.grant()
        self.assertTrue(self.user.has_perms(
            [GLOBAL_RIGHT, UBA_RIGHT], access_requirements=self.business_map, list_evaluation_or=False))
        self.assertFalse(self.user.has_perms(
            [UBA_RIGHT, OTHER_RIGHT], access_requirements=self.business_map, list_evaluation_or=False))

    def test_global_right_does_not_need_a_link(self):
        self.assertTrue(self.user.has_perms(
            [GLOBAL_RIGHT], access_requirements=["core.officer", self.other_officer.uuid]))

    def test_expired_future_and_inactive_links_grant_nothing(self):
        for props in (
            {"date_valid_to": _yesterday()},
            {"date_valid_from": _tomorrow()},
            {"active": False},
        ):
            with self.subTest(**{k: str(v) for k, v in props.items()}):
                UserBusinessAccess.objects.filter(user=self.user).delete()
                cache.clear()
                self.grant(**props)
                self.assertFalse(self.user.has_perms([UBA_RIGHT], access_requirements=self.business_map))

    def test_revoking_the_role_strips_the_right_while_the_link_stays(self):
        self.grant()
        self.assertTrue(self.user.has_perms([UBA_RIGHT], access_requirements=self.business_map))
        UserRole.objects.filter(user=self.user.i_user).update(validity_to=datetime.datetime.now())
        cache.clear()
        self.assertFalse(self.user.has_perms([UBA_RIGHT], access_requirements=self.business_map))

    def test_unknown_model_label_is_ignored(self):
        self.grant()
        self.assertFalse(self.user.has_perms(
            [UBA_RIGHT], access_requirements=["nowhere.nothing", self.officer.uuid]))

    # --- the deprecated form keeps its first meaning ---------------------------

    def test_deprecated_perm_list_form(self):
        """`[label, object_id, [perm_ids]]`: those rights held globally + any link."""
        self.grant()
        requirement = ["core.officer", str(self.officer.pk), [GLOBAL_RIGHT]]
        self.assertTrue(self.user.has_perms([OTHER_RIGHT], access_requirements=[requirement]))
        missing = ["core.officer", str(self.officer.pk), [OTHER_RIGHT]]
        self.assertFalse(self.user.has_perms([OTHER_RIGHT], access_requirements=[missing]))


class RoleRightBagsMutationTest(TestCase):
    """createRole / updateRole carry the two bags (rightsId, ubaRightsId)."""

    def setUp(self):
        cache.clear()
        self.admin = create_test_interactive_user(username="uba_role_admin")

    def bags(self, role):
        valid = RoleRight.objects.filter(role=role, validity_to__isnull=True)
        return (
            sorted(valid.filter(uba=False).values_list("right_id", flat=True)),
            sorted(valid.filter(uba=True).values_list("right_id", flat=True)),
        )

    def create(self, **data):
        return update_or_create_role({
            "name": "UBA bags role",
            "is_system": 0,
            "is_blocked": False,
            "audit_user_id": -1,
            "validity_from": datetime.datetime.now(),
            **data,
        }, self.admin)

    def test_create_role_with_both_bags(self):
        role = self.create(rights_id=[101101, 101102], uba_rights_id=[111002])
        self.assertEqual(([101101, 101102], [111002]), self.bags(role))

    def test_update_moves_a_right_from_one_bag_to_the_other(self):
        role = self.create(rights_id=[101101, 111002], uba_rights_id=[])
        update_or_create_role({"uuid": role.uuid, "rights_id": [101101], "uba_rights_id": [111002]}, self.admin)
        self.assertEqual(([101101], [111002]), self.bags(role))

    def test_update_leaves_the_untouched_bag_alone(self):
        role = self.create(rights_id=[101101], uba_rights_id=[111002])
        update_or_create_role({"uuid": role.uuid, "rights_id": [101102]}, self.admin)
        self.assertEqual(([101102], [111002]), self.bags(role))

    def test_update_drops_the_cached_rights_of_the_role_members(self):
        role = self.create(rights_id=[101101], uba_rights_id=[])
        member = create_test_interactive_user(
            username="uba_role_member", roles=[role.id], custom_props={"is_superuser": False})
        self.assertEqual([], member.i_user.uba_rights)
        update_or_create_role({"uuid": role.uuid, "uba_rights_id": [111002]}, self.admin)
        self.assertEqual([111002], member.i_user.uba_rights)


class UbaFilterTest(RegistryMixin, TestCase):
    def setUp(self):
        cache.clear()
        self.register_link_types()
        self.user = create_test_interactive_user(username="uba_filter_user")
        self.officer = create_test_officer(custom_props={"code": "UBAFLT1"})
        self.other_officer = create_test_officer(custom_props={"code": "UBAFLT2"})

    def test_none_without_any_link(self):
        self.assertIsNone(build_uba_filter_query(self.user, LINK))
        self.assertFalse(has_business_access_links(self.user, LINK))

    def test_none_when_only_another_link_type_is_held(self):
        create_test_user_business_access(self.user, self.officer, OTHER_LINK)
        self.assertIsNone(build_uba_filter_query(self.user, LINK))

    def test_empty_prefix_filters_on_the_primary_key(self):
        create_test_user_business_access(self.user, self.officer, LINK)
        queryset = build_uba_filter_query(self.user, LINK, queryset=Officer.objects.all())
        self.assertEqual([self.officer.id], list(queryset.values_list("id", flat=True)))

    def test_integer_keys_come_back_as_integers(self):
        create_test_user_business_access(self.user, self.officer, LINK)
        self.assertEqual([self.officer.id], business_access_object_ids(self.user, LINK))

    def test_uuid_keys_come_back_as_uuids(self):
        target = create_test_interactive_user(username="uba_filter_target")
        create_test_user_business_access(self.user, target, USER_LINK)
        self.assertEqual([target.id], business_access_object_ids(self.user, USER_LINK))
        queryset = build_uba_filter_query(self.user, USER_LINK, queryset=User.objects.all())
        self.assertEqual([target.id], list(queryset.values_list("id", flat=True)))

    def test_inactive_and_expired_links_do_not_narrow(self):
        create_test_user_business_access(self.user, self.officer, LINK, custom_props={"active": False})
        create_test_user_business_access(
            self.user, self.other_officer, LINK, custom_props={"date_valid_to": _yesterday()})
        self.assertIsNone(build_uba_filter_query(self.user, LINK))

    def test_link_of_another_user_does_not_narrow(self):
        other = create_test_interactive_user(username="uba_filter_other")
        create_test_user_business_access(other, self.officer, LINK)
        self.assertIsNone(build_uba_filter_query(self.user, LINK))


class HasPermsSomewhereTest(RegistryMixin, TestCase):
    def setUp(self):
        cache.clear()
        self.register_link_types()
        role = create_test_role_with_rights(
            name="UBA somewhere", rights=[GLOBAL_RIGHT], uba_rights=[UBA_RIGHT])
        self.user = create_test_interactive_user(
            username="uba_somewhere", roles=[role.id], custom_props={"is_superuser": False})
        self.officer = create_test_officer(custom_props={"code": "UBASMW1"})

    def test_the_global_bag_is_enough(self):
        self.assertTrue(has_perms_somewhere(self.user, [GLOBAL_RIGHT], LINK))

    def test_the_uba_bag_needs_a_link(self):
        self.assertFalse(has_perms_somewhere(self.user, [UBA_RIGHT], LINK))
        create_test_user_business_access(self.user, self.officer, LINK)
        self.assertTrue(has_perms_somewhere(self.user, [UBA_RIGHT], LINK))

    def test_the_link_must_be_under_the_named_credential(self):
        create_test_user_business_access(self.user, self.officer, OTHER_LINK)
        self.assertFalse(has_perms_somewhere(self.user, [UBA_RIGHT], LINK))

    def test_a_right_in_neither_bag_is_refused(self):
        create_test_user_business_access(self.user, self.officer, LINK)
        self.assertFalse(has_perms_somewhere(self.user, [OTHER_RIGHT], LINK))


class UbaQueryResolverTest(RegistryMixin, TestCase):
    """The read side: other users' links need the UBA query right, one's own do not."""

    def setUp(self):
        cache.clear()
        self.register_link_types()
        self.officer = create_test_officer(custom_props={"code": "UBAQRY1"})
        self.user = create_test_interactive_user(
            username="uba_query_user", roles=[], custom_props={"is_superuser": False})
        self.other_user = create_test_interactive_user(
            username="uba_query_other", roles=[], custom_props={"is_superuser": False})
        self.mine = create_test_user_business_access(self.user, self.officer, LINK)
        self.theirs = create_test_user_business_access(self.other_user, self.officer, LINK)

    @staticmethod
    def info(user):
        return SimpleNamespace(context=SimpleNamespace(user=user))

    def links(self, user):
        # the optimizer needs a real ResolveInfo, the branch under test does not
        with patch("core.schema.gql_optimizer.query", side_effect=lambda queryset, info: queryset):
            return list(Query.resolve_user_business_access(None, self.info(user)))

    def test_own_links_without_the_query_right(self):
        self.assertEqual([self.mine], self.links(self.user))

    def test_every_link_with_the_query_right(self):
        with patch.object(CoreConfig, "gql_query_user_business_access_perms", [GLOBAL_RIGHT]):
            role = create_test_role_with_rights(name="UBA query admin", rights=[GLOBAL_RIGHT])
            admin = create_test_interactive_user(
                username="uba_query_admin", roles=[role.id], custom_props={"is_superuser": False})
            links = self.links(admin)
        self.assertIn(self.mine, links)
        self.assertIn(self.theirs, links)

    def test_the_self_view_only_carries_the_links_that_count(self):
        UserBusinessAccess.objects.filter(pk=self.mine.pk).update(active=False)
        self.assertEqual([], self.links(self.user))

    def test_anonymous_reads_nothing(self):
        from graphql_jwt.exceptions import JSONWebTokenError

        with self.assertRaises(JSONWebTokenError):
            self.links(AnonymousUser())
        with self.assertRaises(JSONWebTokenError):
            Query.resolve_uba_link_types(None, self.info(AnonymousUser()))

    def test_row_security_on_the_model(self):
        self.assertEqual([self.mine], list(UserBusinessAccess.get_queryset(None, self.user)))
        self.assertEqual([], list(UserBusinessAccess.get_queryset(None, AnonymousUser())))

    def test_the_registry_is_readable_by_any_user(self):
        codes = [t.code for t in Query.resolve_uba_link_types(None, self.info(self.user))]
        self.assertIn(LINK, codes)
        codes = [t.code for t in Query.resolve_uba_link_types(
            None, self.info(self.user), business_object_model="core.user")]
        self.assertEqual([USER_LINK], [c for c in codes if c.startswith("TEST_")])


class UbaGraphQLTest(RegistryMixin, openIMISGraphQLTestCase):
    """End to end: the caller's own links, with objectId and objectUuid."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = create_test_interactive_user(
            username="uba_gql_user", roles=[], custom_props={"is_superuser": False})
        cls.token = BaseTestContext(user=cls.user).get_jwt()

    def setUp(self):
        super().setUp()
        self.register_link_types()
        self.officer = create_test_officer(custom_props={"code": "UBAGQL1"})
        create_test_user_business_access(self.user, self.officer, LINK)

    def test_own_links_with_object_id_and_uuid(self):
        response = self.query(
            """
            query {
              userBusinessAccess {
                edges { node { objectId objectUuid linkType linkTypeLabel businessObjectModel } }
              }
              ubaLinkTypes(businessObjectModel: "core.officer") { code label models }
            }
            """,
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.token}"},
        )
        content = json.loads(response.content)
        self.assertNotIn("errors", content, content)
        nodes = [edge["node"] for edge in content["data"]["userBusinessAccess"]["edges"]]
        self.assertEqual([{
            "objectId": str(self.officer.pk),
            "objectUuid": str(self.officer.uuid),
            "linkType": LINK,
            "linkTypeLabel": "Accountant",
            "businessObjectModel": "core.officer",
        }], nodes)
        codes = {t["code"] for t in content["data"]["ubaLinkTypes"]}
        self.assertIn(LINK, codes)
        self.assertNotIn(USER_LINK, codes)


class RoleRightUbaColumnGuardTest(TestCase):
    """The f05f21c ordering fix: tblRoleRight.UBA is added before any app migrates."""

    def column_exists(self):
        with connection.cursor() as cursor:
            columns = connection.introspection.get_table_description(cursor, "tblRoleRight")
        return any(column.name.lower() == "uba" for column in columns)

    def test_pre_migrate_receiver_adds_the_missing_column_once(self):
        if connection.vendor != "postgresql":
            self.skipTest("DDL in a test transaction is only rolled back on PostgreSQL")
        from core.migration_guards import ensure_roleright_uba_column_pre_migrate

        with connection.cursor() as cursor:
            cursor.execute('ALTER TABLE "tblRoleRight" DROP COLUMN "UBA"')
        self.assertFalse(self.column_exists())
        ensure_roleright_uba_column_pre_migrate(sender=None, using="default")
        self.assertTrue(self.column_exists())
        # idempotent: 0042 runs the same statement again
        ensure_roleright_uba_column_pre_migrate(sender=None, using="default")
        self.assertTrue(self.column_exists())

    def test_receiver_is_connected_to_pre_migrate(self):
        from django.db.models.signals import pre_migrate

        lookup_keys = [entry[0] for entry in pre_migrate.receivers]
        self.assertTrue(any(key[0] == "core_ensure_roleright_uba_column" for key in lookup_keys))


class UbaAdministrationRightsMigrationTest(TestCase):
    """0043: roles administering users get the matching UBA administration rights."""

    def test_rights_follow_the_user_rights_and_the_run_is_idempotent(self):
        import importlib

        migration = importlib.import_module("core.migrations.0043_uba_rights_for_user_roles")
        role = create_test_role_with_rights(name="UBA user admin", rights=[121701, 121703])
        migration.add_uba_rights(django_apps, None)
        migration.add_uba_rights(django_apps, None)
        granted = sorted(
            RoleRight.objects.filter(role=role, validity_to__isnull=True, uba=False)
            .values_list("right_id", flat=True)
        )
        self.assertEqual([121701, 121703, 122501, 122503], granted)

    def test_rights_are_declared(self):
        self.assertEqual(["122501"], CoreConfig.gql_query_user_business_access_perms)
        self.assertEqual(["122502"], CoreConfig.gql_mutation_create_user_business_access_perms)
        self.assertEqual(["122503"], CoreConfig.gql_mutation_update_user_business_access_perms)
        self.assertEqual(["122504"], CoreConfig.gql_mutation_delete_user_business_access_perms)
