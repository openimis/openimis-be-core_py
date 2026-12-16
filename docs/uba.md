# User Business Access (UBA)

UBA answers "this user acts on that business object". One table, `core.UserBusinessAccess`,
generalises the dedicated associations (claim admin → health facility, `OfficerVillage`,
`PolicyHolderUser`, a user's programs, ...). It decides two different things, deliberately
kept apart:

| Question | Answered by |
| --- | --- |
| *May this user exercise that right on that object?* | `User.has_perms(rights, access_requirements=...)` |
| *Which rows may this user see?* | `Model.get_queryset(queryset, user)`, with `core.uba_filters` |

A link never carries a right. `UserBusinessAccess.link_type` is the **credential** the user
acts under on the object; whether a right follows is answered by the role's **UBA bag**
(`RoleRight.uba = True`). Revoking a role strips the right immediately, and attaching an
object never pulls a role onto a user.

## The table

| Field | |
| --- | --- |
| `user` | `core.User` |
| `content_type`, `object_id` | generic FK to the business object; `object_id` is its primary key as text |
| `link_type` | the credential, a code registered in `core.uba_link_types` (36 characters at most) |
| `active`, `date_valid_from`, `date_valid_to` | only an active link inside its validity window counts |

The same user may hold several credentials on one object: one row each.

## The two right bags (`RoleRight.uba`)

| `RoleRight.uba` | Bag | Granted |
| --- | --- | --- |
| `False` (default) | global, `InteractiveUser.rights` | everywhere, as before |
| `True` | UBA, `InteractiveUser.uba_rights` | only on the objects the user holds a valid link on |

A right in the UBA bag never appears in `rights`, so `has_perms` without a business map
ignores it. Both bags are cached per user and dropped together when a role, its rights or the
user's roles change.

Roles: `createRole` / `updateRole` / `duplicateRole` take `ubaRightsId` next to `rightsId`.
Each bag is reset only when it is sent: a client that only sends `rightsId` leaves the UBA
bag alone. `roleRight(uba: true)` filters on the flag.

## The registry (`core/uba_link_types.py`)

A credential is a registered code, not a foreign key to a role: roles get renamed,
recreated and duplicated by implementers, a code does not. **The module that owns the model
registers the credential**, in its `AppConfig.ready()`:

```python
from core.uba_link_types import register_uba_link_type

register_uba_link_type(
    "PROGRAM",
    _("Member of the program"),
    models=("program.program",),
)
```

- `code`: at most 36 characters, neither numeric nor containing a `.` (`has_perms` tells a
  credential from a right by that shape).
- `models`: the `app_label.model` labels the credential may be used on; empty means any.
- `params`: an open bag. Unknown keys are ignored, so a module may put its own things in
  there. The keys a location row filter reads are listed in `LOCATION_PARAMS`:

| Key | Meaning |
| --- | --- |
| `location_type` | the loc_type the linked Location sits at, `'V'` for a village credential. A code, not a depth, because `LocationConfig.location_types` is deployment configuration |
| `location_field` | for a credential held on a model hanging off a location (a health facility), the field pointing at the Location |
| `include_descendants` | a link also covers what sits below the linked location, so a link granted on a district reaches its villages |
| `include_ancestors` | ... and what sits above |

Core does not interpret these keys yet; they are kept as declared so a location filter can
read them (`get_location_aware_uba_link_types`).

The registry drives the model validation (`UserBusinessAccess.clean`), the django admin
picker, the `ubaLinkTypes` GraphQL query and the business maps without a model label.

A module that must also run where core has no registry yet can guard the import and fall
back to a plain `link_type == "<CODE>"` query on the table (see the program module).

## Permission checks: the business map

`has_perms` consults the UBA bag only when the caller hands it a business map, and only for
the rights the global bag does not cover:

```python
user.has_perms(ProgramConfig.gql_mutation_update_perms,
               access_requirements=["program.program", program_uuid, "PROGRAM"])
```

A map is `[model_label, object_ref]` or `[model_label or None, object_ref, link_type(s)]`:

- `object_ref` is the primary key or the uuid of the object;
- `model_label` may be `None` when the map names a credential: the registry knows which
  models it is declared on;
- `link_type(s)`: one code or a list; left out, any credential on that object satisfies the
  map. An unregistered code matches nothing (and is logged).

Several maps may be given: one matching map is enough. With `list_evaluation_or=False`, every
right must be in the global or the UBA bag.

Deprecated, kept from the first UBA version: `[model_label, object_id, [rights...]]` (the
third element being right ids or django `app.codename` names) still means "those rights held
globally plus any link on the object". `check_authentication(access_requirements=...)`
without rights keeps checking the link alone.

## Row filtering (`core/uba_filters.py`)

Put the rule in `Model.get_queryset(queryset, user)`, never in a resolver: it is the single
entry point GraphQL and the REST/FHIR APIs share.

```python
from core.uba_filters import build_uba_filter_query

queryset = build_uba_filter_query(user, "PROGRAM", prefix="program", queryset=queryset)
```

- `prefix` is the path from the filtered model to the linked object (`''` when the model is
  the linked object); several paths are OR'ed.
- It returns `None` when the user holds no such link: the caller then keeps whatever scope it
  applies otherwise, rather than filtering everything out.
- `business_access_object_ids(user, link_types, model_label)` returns the linked keys, typed
  like the linked model's primary key (int, UUID, ...).
- `has_business_access_links(user, link_types)` is the cheap "any link?" check.

### Opening a query: `has_perms_somewhere`

A search is asked before any row is known, so there is no map to give `has_perms`.
`has_perms_somewhere(user, perms, link_types)` answers it: the global bag, or each right in
the global or UBA bag **and** a valid link under the named credential. The rows are then
narrowed by `get_queryset`, so opening the query grants nothing beyond the linked objects.

## GraphQL

| Query | Who | Returns |
| --- | --- | --- |
| `userBusinessAccess` | any authenticated user: own valid links; with right 122501: everybody's links | `objectId` (primary key), `objectUuid` (uuid of the object, null when its model has none), `linkType`, `linkTypeLabel`, `businessObjectModel`, validity |
| `ubaLinkTypes(businessObjectModel)` | any authenticated user | `code`, `label`, `models`, `params` |

A client builds its `accessRequirements` from `objectUuid`.

## Rights

| Right | |
| --- | --- |
| 122501 | read the links of other users |
| 122502 / 122503 / 122504 | create / update / delete links (declared; no core mutation yet, links are written by modules and the django admin) |

Migration `0043_uba_rights_for_user_roles` grants them to every role holding the matching
user right (121701 → 122501, 121702 → 122502, 121703 → 122503, 121704 → 122504), in the
global bag.

## Migrations and ordering

`0042_roleright_uba` adds `tblRoleRight.UBA`. Because `migrate` plans the apps
alphabetically, a migration of another app reading role rights through the live `RoleRight`
model could run before it. `core.migration_guards` therefore adds the column from core's
`pre_migrate` receiver, before any app migrates, and 0042 adds it only when still missing.

## Not in core

The credential-specific uses live in the modules that own the models: which credential a
claim, an insuree or a policy answers to, a location-tree filter reading `params`, the
backfill of the claim admin and enrolment officer tables into UBA. See the Cameroon fork
(`mngoe/openimis-be-core_py`, branch `feature/uba`) for one implementation.

## Tests

`core/tests/test_uba.py`: the registry, the two bags, the UBA branch of `has_perms` (models
with integer and uuid keys, credentials, validity, revocation, the deprecated form), the role
mutations, the row filters, `has_perms_somewhere`, the GraphQL read side, the migration guard
and the rights migration.
