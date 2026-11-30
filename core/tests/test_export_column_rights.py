"""
OP-3353 / CVE-2026-82491: ``ExportableQueryModel.create_csv_export`` must not let a
client-chosen export column reach ``values_list`` when that column names a secret field
or follows an unsafe (reverse / many-to-many / non-forward) relation path.

The export used to hand the requested columns straight to ``values_list``, so a column
such as ``i_user__password`` put the user's password hash into the CSV. This test drives
``create_csv_export`` with a stub queryset that records the columns it would pass to
``values_list`` (and stops there, before any DataFrame or database write), so it needs no
database and runs unchanged on the unpatched branch - where
``test_a_secret_column_never_reaches_values_list`` fails because the secret column is
still forwarded.
"""

from django.test import SimpleTestCase

from core.models import ExportableQueryModel, User


class _Stop(Exception):
    """Raised by the stub once the columns to export are known, to end the call early."""


class _StubQuery:
    def sql_with_params(self):
        return ("", ())


class _CaptureQueryset:
    """Mimics just enough of a queryset for ``create_csv_export`` to reach values_list."""

    model = User

    def __init__(self):
        self.query = _StubQuery()
        self.captured = None

    def values_list(self, *columns):
        self.captured = list(columns)
        raise _Stop()


def _columns_reaching_values_list(values):
    qs = _CaptureQueryset()
    try:
        ExportableQueryModel.create_csv_export(qs, values, user=None, column_names={})
    except _Stop:
        pass
    return qs.captured


class ExportColumnHookTestCase(SimpleTestCase):
    def test_a_secret_column_never_reaches_values_list(self):
        columns = _columns_reaching_values_list(["id", "username", "i_user__password"])
        self.assertIsNotNone(columns)
        self.assertNotIn("i_user__password", columns)

    def test_a_private_key_column_never_reaches_values_list(self):
        columns = _columns_reaching_values_list(["id", "i_user__private_key"])
        self.assertNotIn("i_user__private_key", columns)

    def test_the_columns_the_ui_sends_still_reach_values_list(self):
        columns = _columns_reaching_values_list(["id", "username", "i_user", "i_user__id"])
        self.assertEqual(columns, ["id", "username", "i_user", "i_user__id"])

    def test_export_with_only_refused_columns_raises_rather_than_exporting_everything(self):
        """`values_list()` with no column would return every column of the model."""
        with self.assertRaises(PermissionError):
            _columns_reaching_values_list(["i_user__password"])
