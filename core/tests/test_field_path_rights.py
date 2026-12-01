"""
OP-3353 / CVE-2026-82491: a client-supplied export/dedup column path may only follow
forward relations and must never name a secret field.

`field_path_relations` walks a Django ``a__b__c`` path over the model metadata: only
forward foreign keys and one-to-one relations are followed, a segment that looks like a
secret is refused, and a reverse/m2m relation, an unknown field or a lookup after a
concrete field is refused. `refuse_unsafe_field_paths` drops the refused paths and fails
closed when none survive.

These are the rights-independent cases of develop's ``test_field_path_rights`` /
``test_export_column_rights``; the per-model query-right cases (CVE-2026-82492) are not
part of this backport (see ``core.rights_scope``).
"""

from django.test import SimpleTestCase

from core.models import InteractiveUser, User
from core.rights_scope import (
    FIELD_PATH_INVALID,
    FIELD_PATH_SECRET,
    FieldPathRefused,
    field_path_relations,
    refuse_unsafe_field_paths,
)


class FieldPathRelationsTestCase(SimpleTestCase):
    # --- the columns the UI sends: allowed ----------------------------------
    def test_own_concrete_columns_cross_nothing(self):
        for path in ("id", "username"):
            self.assertEqual(field_path_relations(User, path), [], path)

    def test_own_foreign_key_column_crosses_nothing(self):
        """`i_user` alone is the id stored on the root row: no join."""
        self.assertEqual(field_path_relations(User, "i_user"), [])

    def test_foreign_key_followed_by_its_target_field_crosses_nothing(self):
        """`i_user__id` is the stored foreign-key value, not a join."""
        self.assertEqual(field_path_relations(User, "i_user__id"), [])

    def test_the_columns_the_ui_sends_all_survive(self):
        paths = ["id", "username", "i_user", "i_user__id"]
        self.assertEqual(refuse_unsafe_field_paths(User, paths), paths)

    # --- secret fields: refused whatever the rights -------------------------
    def test_secret_segment_across_a_relation_is_refused(self):
        for path in (
            "i_user__password",
            "i_user__private_key",
            "i_user__stored_password",
        ):
            with self.assertRaises(FieldPathRefused) as caught:
                field_path_relations(User, path)
            self.assertEqual(caught.exception.reason, FIELD_PATH_SECRET, path)

    def test_secret_root_segment_is_refused(self):
        for path in ("private_key", "password"):
            with self.assertRaises(FieldPathRefused) as caught:
                field_path_relations(InteractiveUser, path)
            self.assertEqual(caught.exception.reason, FIELD_PATH_SECRET, path)

    # --- structurally refused -----------------------------------------------
    def test_unknown_field_is_refused(self):
        with self.assertRaises(FieldPathRefused) as caught:
            field_path_relations(User, "no_such_field")
        self.assertEqual(caught.exception.reason, FIELD_PATH_INVALID)

    def test_many_to_many_relation_is_refused(self):
        for path in ("groups", "groups__name"):
            with self.assertRaises(FieldPathRefused) as caught:
                field_path_relations(User, path)
            self.assertEqual(caught.exception.reason, FIELD_PATH_INVALID, path)

    def test_lookup_after_a_concrete_field_is_refused(self):
        with self.assertRaises(FieldPathRefused) as caught:
            field_path_relations(User, "username__icontains")
        self.assertEqual(caught.exception.reason, FIELD_PATH_INVALID)

    def test_empty_path_is_refused(self):
        with self.assertRaises(FieldPathRefused) as caught:
            field_path_relations(User, "")
        self.assertEqual(caught.exception.reason, FIELD_PATH_INVALID)


class RefuseUnsafeFieldPathsTestCase(SimpleTestCase):
    def test_a_refused_column_is_dropped_and_the_rest_kept(self):
        self.assertEqual(
            refuse_unsafe_field_paths(User, ["id", "i_user__password", "username"]),
            ["id", "username"],
        )

    def test_all_columns_refused_raises_rather_than_exporting_everything(self):
        """`values_list()` with no column returns every column of the model."""
        with self.assertRaises(PermissionError):
            refuse_unsafe_field_paths(User, ["i_user__password"])

    def test_no_columns_requested_is_left_untouched(self):
        self.assertEqual(refuse_unsafe_field_paths(User, []), [])
