"""Schema the live models need before *other* apps' migrations run.

Since UBA, the live ``RoleRight`` model carries a ``uba`` field, so any query
through it selects ``tblRoleRight.UBA``. ``migrate`` plans the apps
alphabetically: on a database where core's UBA migration (0042) has not run
yet, a migration of another app reading or writing role rights through the
live model -- or code reached from one, such as a user's ``rights`` -- would
fail with 'column tblRoleRight.UBA does not exist'. Dependencies cannot fix
that order, many modules being installed from PyPI.

So the column is added once, from core's pre_migrate receiver (all pre_migrate
receivers run before any migration), and 0042 adds it only when it is still
missing; its model state is unchanged.

First met on the Cameroon fork, where data migrations of api_fhir_r4,
calculation, claim, contract, ... inserted role rights through the live model
(``core.utils.insert_role_right_for_system``, a no-op on develop since).
"""
import logging

from django.db import connections

logger = logging.getLogger(__name__)

TABLE = "tblRoleRight"
COLUMN = "UBA"


def _sql(vendor):
    if vendor == "postgresql":
        return f'ALTER TABLE "{TABLE}" ADD COLUMN IF NOT EXISTS "{COLUMN}" boolean NOT NULL DEFAULT false'
    if vendor == "microsoft":
        return (
            f"IF COL_LENGTH('{TABLE}', '{COLUMN}') IS NULL "
            f"ALTER TABLE [{TABLE}] ADD [{COLUMN}] bit NOT NULL "
            f"CONSTRAINT [DF_{TABLE}_{COLUMN}] DEFAULT 0"
        )
    return None


def ensure_roleright_uba_column(using="default"):
    """Add tblRoleRight.UBA when the table exists without it. Idempotent."""
    connection = connections[using]
    sql = _sql(connection.vendor)
    if sql is None:
        return False
    with connection.cursor() as cursor:
        if TABLE not in connection.introspection.table_names(cursor):
            # an empty database: core's migrations create the table, column included
            return False
        cursor.execute(sql)
    return True


def ensure_roleright_uba_column_pre_migrate(sender, using="default", **kwargs):
    """pre_migrate receiver, connected for the core app only (it fires once per app)."""
    try:
        ensure_roleright_uba_column(using)
    except Exception as exc:  # never block a migrate on the guard itself
        logger.warning("Could not ensure %s.%s before migrating: %s", TABLE, COLUMN, exc)


def add_uba_column_if_missing(apps, schema_editor):
    """RunPython body of core 0042: the column may already exist (see above)."""
    ensure_roleright_uba_column(schema_editor.connection.alias)


def _drop_sql(vendor):
    if vendor == "postgresql":
        return f'ALTER TABLE "{TABLE}" DROP COLUMN IF EXISTS "{COLUMN}"'
    if vendor == "microsoft":
        return (
            f"IF COL_LENGTH('{TABLE}', '{COLUMN}') IS NOT NULL BEGIN "
            f"ALTER TABLE [{TABLE}] DROP CONSTRAINT IF EXISTS [DF_{TABLE}_{COLUMN}]; "
            f"ALTER TABLE [{TABLE}] DROP COLUMN [{COLUMN}] END"
        )
    return None


def drop_uba_column(apps, schema_editor):
    """Reverse of core 0042. Rights flagged UBA are lost with the column."""
    sql = _drop_sql(schema_editor.connection.vendor)
    if sql is not None:
        schema_editor.execute(sql)
