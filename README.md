# openIMIS Backend Core reference module
This repository holds the files of the openIMIS Backend Core reference module.
It is a required module of [openimis-be_py](https://github.com/openimis/openimis-be_py).

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](https://www.gnu.org/licenses/agpl-3.0)
[![CI](https://github.com/openimis/openimis-be-core_py/actions/workflows/ci.yml/badge.svg?branch=develop)](https://github.com/openimis/openimis-be-core_py/actions/workflows/ci.yml?query=branch%3Adevelop)

## ORM mapping:
* UUIDModel: abstract model for new entities (and later on migrated entities), enforcing the use of UUID is identifier
* VersionedModel: abstract model implementing the legacy 'in table archiving' mechanism
* HistoryModel: abstract model implementing the django-simple-history archiving mechanism with standard mutations 
* HistoryBusinessModel: abstract model implementing the django-simple-history archiving mechanism with ValidFrom and ValidTo date and with standard and replace mutations
* core_ModuleConfiguration > ModuleConfiguration: a generic entity each module should use to let (admin)users provide the expected configuration (via a central management console).
* core_FieldControl > FieldControl: allow to hide or mark readonly fields in UI (tables, forms,...)
* tblLanguages > Language: in openIMIS, UI language defined, by user from database (i.e. not the browser settings, request parameter,...)
* tblUsers > InteractiveUser: the openIMIS legacy users, with access to frontend (see openimis-fe_js project)
* tblRole > Role: the openIMIS legacy roles (apply only on InteractiveUser)
* tblRoleRight > RoleRight: the openIMIS legacy rights (apply only on InteractiveUser)
* tblUserRole > UserRole: m-n link between users and their roles
* tblOfficer > Officer (Known usages: policy.models.Policy and claim.models.Feedback)
* core_TechnicalUser > TechnicalUser: backend-only users (external apps using FHIR API,...)
* core_User > User: aggregate entity to bridge Django security on either InteractiveUser (i_user) or TechnicalUser (t_user)
* core_User_groups > UserGroup: bridge of custom User model to Django permission model
* core_Mutation_Log > MutationLog: the generic audit/tracking of any GraphQL mutation (payload as json)


## Listened Django Signals
None

## GraphQL Queries
* module_configurations
* mutation_logs
* role
* role_right
* modules_permissions
* languages

## GraphQL Mutations
* createRole
* updateRole
* deleteRole
* duplicateRole

## Login and the second factor

`tokenAuth(username, password, otp, otpDevice)` is the login. `otp` and
`otpDevice` are optional; a client that knows nothing about a second factor is
unchanged.

| Client sends | User has a confirmed second-factor device | Result |
|---|---|---|
| `username`, `password` | no | token |
| `username`, `password` | yes | `errors[0].message` = `SECOND_FACTOR_REQUIRED`, `data.tokenAuth` null |
| `username`, `password` | no, **and the policy binds the user** | `errors[0].message` = `SECOND_FACTOR_ENROLMENT_REQUIRED`, `data.tokenAuth` null |
| + `otp` | yes | token - the code is tried against every confirmed device |
| + `otp`, `otpDevice` | yes | token - tried against that device only |
| + wrong `otp` | yes | `INVALID_SECOND_FACTOR` |
| + `otp`, device backing off | yes | `SECOND_FACTOR_THROTTLED`, `errors[0].extensions.lockedUntil` (ISO-8601) |

All four are returned with HTTP 200, the way `INCORRECT_CREDENTIALS` is, and
repeated in `errors[0].extensions.code`. A rejected code counts as a failed
login for the `axes` lockout, so the limit configured with
`LOGIN_LOCKOUT_FAILURE_LIMIT` covers the whole login.

`otpDevice` is a django-otp `persistent_id` (`otp_totp.totpdevice/3`). It is
re-checked against the user server-side; a device that is not theirs reads as
`INVALID_SECOND_FACTOR`.

Whether a login needs a second factor is decided by `core.auth.login.mfa_required`,
in one place, from two things: a user who has enrolled a confirmed device must use
it, whatever the policy says, and the deployment's policy may bind users who have
not enrolled. A bound user with no device is refused with
`SECOND_FACTOR_ENROLMENT_REQUIRED` and has to enrol before they can log in.

Enrolling a device binds the next login, not the sessions already open: a token
issued on the password alone before the enrolment stays valid until it expires.
To end those too, sign the account out everywhere (`signOutEverywhere`).

The same flow serves the REST login `POST /api/api_fhir_r4/login/`: `otp` and
`otp_device` in the JSON body, the same four codes as `{"detail": <code>}`
with HTTP 401, `locked_until` alongside when throttled.

### Configuring who must use a second factor

Two keys in the `core` module configuration (`core_ModuleConfiguration`,
`module = "core"`, `layer = "be"`), over these defaults:

```json
{
  "second_factor_policy": "optional",
  "second_factor_mandatory_roles": []
}
```

| `second_factor_policy` | binds |
|---|---|
| `optional` | only users who enrolled a device (the default: nothing changes for existing deployments) |
| `per_role` | users holding a role named in `second_factor_mandatory_roles`, plus every superuser, every holder of the IMIS Administrator role, and every account that can open the Django admin |
| `mandatory` | every interactive user, plus every account that can open the Django admin |

A technical user - the kind of account an integration authenticates with - is
outside every policy as long as it is not privileged: no staff flag, no
superuser flag on its user row. Such an account has no admin access and no
rights of its own, and it is why HTTP Basic stays enabled at all. A technical
user that is privileged is a different thing: it opens the Django admin like any
administrator, so a policy binds it, and it then has to log in through the token
flow with a code like anyone else. Ticking `is_superuser` when editing a
technical user in the Django admin also makes it staff, so that is the form a
privileged technical account normally takes.

The row is validated when saved: an unknown policy value, or a role name that
matches no existing role, is refused rather than silently exempting anyone. A
change saved from inside the application - the Django admin, a mutation -
applies without a restart in the process that saved it. Other worker processes
of a multi-process server, and a change made by direct SQL or from a separate
`manage.py shell`, pick it up only when they restart. If the configuration
cannot be read, that process refuses the logins of users without a device
(integration accounts aside) until a later read succeeds; it never falls back
to `optional`.

**Renaming a role that the mandate names takes those users out of it.** The
mandate matches on the role's name, and renaming a role keeps its id and moves
only its name, so a name that was valid when it was configured can stop
matching later. Nothing detects that at the moment it happens: the users the
entry covered simply stop being required to use a second factor. A startup
check (`core.auth.W002`) reports any configured name that no longer resolves, so
the next restart says so - but if you rename a role, update this configuration
in the same change.

A bound user with no device is refused at login with
`SECOND_FACTOR_ENROLMENT_REQUIRED` and enrols from that refusal - [Enrolling
an authenticator](#enrolling-an-authenticator) - so turning on `per_role` or
`mandatory` locks nobody out. Tell the users it binds first, though: their
next login is an enrolment.

Until a user has enrolled, their account is exactly as strong as their
password, because enrolling is what the password still buys. Whoever submits
the first successful enrolment owns the factor from then on, and the rightful
user has to go to an administrator for a reset. So a binding policy protects
accounts that have enrolled; it does not protect one whose password leaked
before anybody enrolled it. Enrol promptly after turning it on, and treat the
window between the two as the risk it is.

Delegating the requirement to an identity provider later is a change to
`mfa_required` alone; nothing else decides.

### Enrolling an authenticator

Two mutations, both authenticated with the password rather than a session,
because a user the policy binds cannot log in until they have a device. A user
the policy leaves free already logs in on the password, so for them the
request must also carry their own token: otherwise a stolen password could
bind the thief's authenticator, and a password reset removes no device. Both
refuse a user who already has a confirmed device, so a password alone cannot
add a second one - that takes an administrator's reset first.

    mutation { enrolSecondFactor(input: {username: "...", password: "...", clientMutationId: "x"}) { method totp { configUrl secret } success error } }

`method` says which method was begun — `TOTP` is the only one today — and that
method's material comes back in the field named after it. `totp.configUrl` is
the `otpauth://` URI to show as a QR code (the issuer is `OTP_TOTP_ISSUER`);
`totp.secret` is the same key in base32, for typing in by hand. The device they
describe counts for nothing until it is confirmed, and calling this again
replaces it.

The shape is nested because what a method hands back is the part that does not
generalise. A client reads `method`, then the field named by it, and keeps
working unchanged when another method is added beside this one.

    mutation { confirmSecondFactor(input: {username: "...", password: "...", otp: "123456", clientMutationId: "x"}) { codes success error lockedUntil } }

`otp` is a current code from the app that scanned it. On success the device is
confirmed and `codes` is the user's first set of ten recovery codes, returned
once - from here on `issueRecoveryCodes` is the only way to get more. **No
token is issued.** The user logs in through `tokenAuth` next, with a *later*
code: the one that confirmed is spent, and re-sending it reads as
`INVALID_SECOND_FACTOR`. A client should show the codes, then send the user to
the login with a hint to wait for the app's next code.

Every refusal is `success: false` with the reason in `error`:
`INCORRECT_CREDENTIALS` (the password); `SECOND_FACTOR_LOGIN_REQUIRED` (the
policy leaves this user free, and the request carries no token of theirs);
`SECOND_FACTOR_ALREADY_ENROLLED` (a confirmed device exists); `SECOND_FACTOR_ENROLMENT_REQUIRED` (nothing is
pending - call `enrolSecondFactor` first); `SECOND_FACTOR_REQUIRED` (no code
sent); `INVALID_SECOND_FACTOR`; `SECOND_FACTOR_THROTTLED`, with `lockedUntil`
(ISO-8601); the login's own wording when a field is empty; and the lockout
message when the address has too many failed logins. A wrong password counts
as a failed login for the `axes` lockout, as it does anywhere. A wrong code
does not - the caller was just handed the secret it derives from, so it is a
mistyped code, not a guess - and the device's own back-off limits retries
against it instead.

Under the default `optional` policy this is how a user opts in, from a
logged-in session. Under
`per_role` or `mandatory` it is how a bound user gets past
`SECOND_FACTOR_ENROLMENT_REQUIRED`, and the reason that refusal is not a
lockout: a client that receives it takes the user here.

### Recovery codes and resetting a user's second factor

Two mutations, for two situations.

**The user still has a device and wants new recovery codes.**

    mutation { issueRecoveryCodes(input: {otp: "123456", clientMutationId: "x"}) { codes success error lockedUntil } }

`otp` is a current code from any confirmed device, a recovery code included.
`codes` is the new set of ten, returned once and never again; the previous set
is gone. On failure `success` is false and `error` is the code `tokenAuth`
would have given: `SECOND_FACTOR_ENROLMENT_REQUIRED` (no confirmed device),
`SECOND_FACTOR_REQUIRED` (no code sent), `INVALID_SECOND_FACTOR`,
`SECOND_FACTOR_THROTTLED`, which carries `lockedUntil` (ISO-8601) alongside.
This is not a login, so a wrong code here does not count towards the `axes`
lockout; django-otp's per-device back-off is what slows it down.

**The user has lost every device.** An administrator resets them:

    mutation { resetUserSecondFactor(input: {uuid: "<core_User id>", clientMutationId: "x"}) { internalId } }

Every device of every class is removed and the user's sessions are ended
through the same not-before a password change moves, in one transaction. It
needs the right `121705` (`gql_mutation_reset_second_factor_perms`), which
superusers and the IMIS Administrator role hold implicitly; it is deliberately
not the update-users right, since getting past a second factor is the one
thing a password reset cannot do. Every attempt, granted or refused, is a row
in `core_Mutation_Log` with the caller, the target's uuid and the outcome,
linked to the user through `core_UserMutation`. A technical user cannot be
reset this way: they have no not-before to move, so their sessions could not
be ended and the request is refused rather than half-honoured.

After a reset the user is unenrolled. Under the default `optional` policy they
log in on the password alone; under `per_role` or `mandatory` they are refused
with `SECOND_FACTOR_ENROLMENT_REQUIRED` until they enrol again, which they do from that
refusal with `enrolSecondFactor` and `confirmSecondFactor`. `users { hasSecondFactor }` says whether a user has
anything to reset.

The django-otp device models are not exposed on the Django admin. Removing a
device there would need no right of its own, write no record, and leave every
session the lost device opened still running.

### Adding a channel that sends the code (SMS, WhatsApp, email)

A server-sent code is a django-otp `SideChannelDevice` whose
`generate_challenge()` delivers it (`otp_email.EmailDevice` is one that ships
with the library).

**Confirming does not change** — `confirmSecondFactor` takes a username, a
password and a code, whatever produced that code. What a channel adds is its
own way to *begin*, which is the half where methods differ: one hands back a
secret to scan, the other is told a destination and sends to it. Sending also
costs money, so an endpoint that sends on a password alone needs a rate limit
keyed on the destination rather than on the caller's address.

To add such a channel:

1. install the device class;
2. add one mutation, `requestSecondFactorCode(username, password, otpDevice)`,
   that verifies the password the way `enrolSecondFactor` does
   (`check_lockout`, then `user_authentication`), checks the device is the
   user's, and calls
   `device.generate_challenge()`;
3. the client then calls `tokenAuth` with `otp` and the same `otpDevice`.

If the client needs to know which devices the user has in order to pick one,
that list belongs in the `extensions` of `SECOND_FACTOR_REQUIRED`.

## Generic features

### Calendars
This module provides a configurable calendar 'mount' abstracting all calendar aspects(fields, dates and calculations,...) from the other modules.
Using the core.calendar and core.datetime, you enable your module to non-Gregorian calendars.
Today, openIMIS supports Gregorian and Nepali calendars.
The mounted calendar and datetime provide helpers method to perform date calculations according to the configured calendar (add months, years,....)

Ensure you profit from this feature by importing calendar and datetime from core instead of the python standard ones:
```
from core import calendar, datetime
```
Your models should also use the provided custom fields:
```
from core.fields import DateField, DateTimeField
```

### UserManager
openIMIS backend is configured for SSO, receiving the user (login) in the REMOTE_USER http header. Since django security is defined upon User (core_User table), the UserManager auto-provision the received login (REMOTE_USER) as User, binding it (i_user) to the corresponding InteractiveUser record.
The auto-provisioning assigns a default Group (name can be parameterized) from which django permissions are calculated (with UserRole - Role - RoleRight contributed from InteractiveUser).
Note: if not existing, the default group is created at startup.

### Language Support for Role Labels
Role names are displayed in the user's selected language using Django's translation system with .po and .mo files. If a translation is available for the user's language (e.g., fr), the translated role name is shown. Otherwise, it falls back to the default role name. This ensures localized role labels are displayed based on the user's language preferences, managed through translation files rather than a database column.

### Mutations & Signals
The OpenIMISMutation class of this module provides the template code for
all openIMIS mutations. Based on "async_mutations" it detaches (or not)
the processing to a workers process (via queuing). It also automatically
triggers 4 signals per mutation: one at a global level (should you want
to listen to all mutations, regardless of module) and 3 at module level:
* **signal_mutation_module_validate**: this is called when validating the
  requested mutation. Returning errors here will reject the mutation
  (see below)
* **signal_mutation_module_before_mutating**: sent after the validation and
  before performing the actual mutation, in the same transaction. It is sent
  before the mutation has checked the caller's rights, so whatever a receiver
  changes is rolled back when the mutation then raises or returns errors. With
  async mutations it is sent by the worker, not by the request that queues the
  job. Its receivers' return values are ignored: refuse a mutation from the
  validate signal instead.
* **signal_mutation_module_after_mutating**: sent when the mutation has
  finished

To register a module on a (mutation) signal, one can register a callback
via bind_signals() in his module's schema.py file.

```
from core.schema import signal_mutation_module_validate, signal_mutation_module_before_mutating, signal_mutation_module_after_mutating


def on_claim_mutation(sender, **kwargs):
    errors = []
    # errors.extend(trigger_my_extension(kwargs))
    return errors


def bind_signals():
    signal_mutation_module_validate["claim"].connect(on_claim_mutation)
```

If the callback raises an exception, the mutation is marked as failed,
with a generic error message.

If the callback returns an array of error message:
```
[{'message': 'message to the user', 'code': 'optional error code', 'detail': 'optional error detail'}]
```
If the callback returns None (or an empty array), the mutation is marked as successful.

__Important Note__: by default the callback is executed __in transaction__ and, as a consequence, will (in case of exception/errors) cancel the complete mutation. If this is not the desired behaviour, the callback must explicitly detach to separate transaction (process).

#### Extending mutations with signals
Signal callbacks could use mutationExtensions JSON field to receive additional data from mutation payload. This
feature allows to extend mutations with a new module without modifying the base mutation.

#### Service signals 
In addition, the core provides the possibility to register additional signals via 
the `register_service_signal` decorator. Registered signals are stored in
the `core.signals.REGISTERED_SERVICE_SIGNALS` dictionary. Signal name has to be unique.  
**Example use:**
```python
@register_service_signal('create_policy', PolicyServiceClass)
def create_policy(self, *args, **kwargs):
    ...
```
Will create new RegisteredServiceSignal instance available from  
`REGISTERED_SERVICE_SIGNALS['create_policy'].`

When running the application, the modules are searched for the `bind_service_signals()` 
function in the module_name/signals.py directory. This method should use `core.signals.bind_service_signal`
function to connect new signals. Receivers can be registered also in other places.

#### Modules Scheduled Tasks
To add a scheduled task directly from within a module, add the file `scheduled_tasks.py` 
in the module package. From there, the function `schedule_tasks` accepting `BackgroundScheduler` 
as argument must be accessible. 

**Example content of scheduled_tasks.py:**
```python
def module_task():
    ...

def schedule_tasks(scheduler: BackgroundScheduler): # Has to accept BackgroundScheduler as input
    scheduler.add_job(
        module_task,
        trigger=CronTrigger(hour=8),  # Daily at 8 AM
        id="custom_schedule_id",  # Must be unique across application
        max_instances=1
    )    
```
Task will be automatically registered, but it will not be triggered unless `SCHEDULER_AUTOSTART` setting is
set to `True`.

### Graphene Custom Types & Helper Classes/Methods
* schema.SmallInt: Integer, with values ranging from -32768 to +32767
* schema.TinyInt: Integer (8 bit), with values ranging from 0 to 255
* utils.filter_validity: many openIMIS entities have a validity_from/validity_to, this filters provides a helper implementing the validity logic based on date (today if None)
Sample usage:
```
Insuree.objects.get(
        Q(chf_id=kwargs.get('chfId')),
        *filter_validity(**kwargs)
    )
```
* schema.node_field: the relay `node(id:)` field (`graphene.relay.Node.Field()`)
  refused to anonymous callers. The assembly declares `node` with it; use it
  for any other `node` field too. Which rows an authenticated caller reaches
  is still up to each type's row security (`ScopedQuerysetMixin`).
* utils.prefix_filterset: helper method to provide dynamic filtering on related (FK) entities
Sample usage:
```
class ClaimGQLType(DjangoObjectType):
    """
    Main element for a Claim. It can contain items and/or services.
    The filters are possible on BatchRun, Insuree, HealthFacility, Admin and ICD in addition to the Claim fields
    themselves.
    """

    class Meta:
        model = Claim
        exclude_fields = ('row_id',)
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "uuid": ["exact"],
            "code": ["exact", "istartswith", "icontains", "iexact"],
            "status": ["exact"],
            "date_claimed": ["exact", "lt", "lte", "gt", "gte"],
            "date_from": ["exact", "lt", "lte", "gt", "gte"],
            "date_to": ["exact", "lt", "lte", "gt", "gte"],
            "feedback_status": ["exact"],
            "review_status": ["exact"],
            "claimed": ["exact", "lt", "lte", "gt", "gte"],
            "approved": ["exact", "lt", "lte", "gt", "gte"],
            "visit_type": ["exact"],
            **prefix_filterset("icd__", DiagnosisGQLType._meta.filter_fields),
            **prefix_filterset("admin__", ClaimAdminGQLType._meta.filter_fields),
            **prefix_filterset("health_facility__", HealthFacilityGQLType._meta.filter_fields),
            **prefix_filterset("insuree__", InsureeGQLType._meta.filter_fields),
            **prefix_filterset("batch_run__", BatchRunGQLType._meta.filter_fields)
        }
        connection_class = ExtendedConnection
```
* schema.OrderedDjangoFilterConnectionField: extension of the `graphene_django.filter.DjangoFilterConnectionField` class, providing a generic implementation of the `orderBy` GraphQL query parameter
Sample usage:
```
class Query(graphene.ObjectType):
    claims = OrderedDjangoFilterConnectionField(
        ClaimGQLType, orderBy=graphene.List(of_type=graphene.String))
```
* ExtendedConnection: extension of the `graphene.Connection` class, implementing the `totalCount` and `edgesCount` GraphQL Pagination values.

#### GQL Decorators
* @mutation_on_uuids_from_filter: additional decorator for async_mutate allowing executing mutations by filters instead
of list of uuids. Example usage (claim submit mutation from claim module):
```python
__filter_handlers = {
        'services': 'services__service__code__in',
        'items': 'items__item__code__in'
    }
...
@classmethod
@mutation_on_uuids_from_filter(Claim, ClaimGQLType, 'additional_filters', __filter_handlers)
def async_mutate(cls, user, **data):
    ...
```
### Django Admin
It also provides the admin console forms (UI), including the
TechnicalUserForm (ability to add technical users from the console)

### Django Lookup
* jsoncontains - the module introduces an additional `jsoncontains` filtering parameter to the django query, 
  which allows filtering by json field attributes in the SQL Server database. Filtering by simple data types and nested 
  arguments. The use is as follows:
  ```
  claim.objects.filter(json_ext__jsoncontains={'amount': 10.00, 'address': { 'country': 'X', 'city': 'Y'}})
  ```
* jsoncontainskey - another custom filtering parameter for json fields. Equivalent to `__contains` search on
  underlying serialized json string. It allows queries as:
  ```
  claim.objects.filter(json_ext__jsoncontainskey='amount')
  ```
  This query searches for `"amount":` in json string, so it will match keys in nested json objects
  
### WebSocket client
The module gives access to WebSocket clients allowing external socket communication. 
Two types of clients are available: 
* `BaseWebSocketClient` - for sending synchronous requests.
* `AsyncWebSocketClient` - for asynchronous communication.

Content of `send` can be string or bytes.
The `add_action_on_receive(callable)` method allows defining custom action to be performed 
when message is received from the server. If no action is set the client returns received messages in `receive()` method. 
Client require opening connection before sending and receiving messages. 
It is also possible to open connection temporally in with context:

```
socket = BaseWebSocketClient('ws://socket_url')
with websocket_instance.connect() as connection: # keeps connection open
  socket_instance.send("message") # sends message
```

    
## Additional endpoints
* core/users/current_user: provides information on the logged (in
  session) user: login, rights, attached health facility,...
  
## Abstract calculation rule class
* core/abs_calculation_rule: here is defined the abstract calculation rule class that might be used
    for defining some calculation rules.
* class is a representation of calculation rule. Here are defined some information about rule and how some actions 
    are implemented. 
* members
  - version (static) - the version is used to keep track of the changes in the version of the calculation rule,
  - status - integer, {inactive, future, active, archived}
  - uuid (static) -  to follow the version of the calculation
  - calculation_rule_name (static) - short name of the calculation rule
  - description (static) - text about the calculation rule how works, for what purpose is defined etc
  - list of impacted class and parameters - the representation of available parameters and their values/properties for chosen model. Example:
 ```
CLASS_RULE_PARAM_VALIDATION = [
    {
        "class": "ContributionPlan",
        "parameters": [
            {
                "type": "select",
                "name": "rate",
                "label": {
                    "en": "Percentage of income",
                    "fr": "Pourcentage du salaire"
                },
                "rights": {
                    "read": "151201",
                    "write": "151202",
                    "update": "151203",
                    "replace": "151206",
                },
                'optionSet': [
                    {
                        "value": "5",
                        "label": {
                            "en": "5%",
                            "fr": "5%"
                        }
                    },
                    {
                        "value": "10",
                        "label": {
                            "en": "10%",
                            "fr": "10%"
                        }
                    },
                    {
                        "value": "15",
                        "label": {
                            "en": "15%",
                            "fr": "15%"
                        }
                    },
                ],
                "default": "5"
            },
   },
]
```
* abstract methods defined on rule level
  - ready() - method to register signals so as to wait for actions. This method makes sure the calculation is registered - status "active" 
    (if not the line should be added with "inactive status") and register the signals only if it is active
    all rules, if active will have to register to the signal sent by "getRuleDetails"
  - check_calculation(instance) - this function will get the calculation relative the instance
  - active_for_object(object, context) - this method will contains the checks if the calculation need to be executed for the object on that context. 
      The default context will be:
      - create
      - update 
      - delete
      - submit
      - amend
      - replace
      - check
      - validate
     
    This function is required because the same class can have different calculation based on the object members values (like product etc)
 
  - calculate(instance, *args) - Function that will do the calculation based on the parameters
  - get_linked_class(List[classname]) - that function will return the possible instance that can have a link to the calculation
  - convert(instance, convert_to, **argv) - Convert on or several object toward another type, especially to invoice or bill . It will check the from-to, and the rights then will call the Function Name with agrv as parameters
* generic methods defined on abstract class level
  - get_rule_name(classname) - return an object which is representation of calculation rule
  - get_rule_details(classname) - return the data about class and parameters
  - get_parameters(class_name, instance) - Function to obtain the required parameter and its properties for an instance of certain model. 
      This function is registered to the module signal via the ready function if the rule is active
  - run_calculation_rules(instance, context) - trigger the calculations. This function is registered to the module signal via the ready function if the rule is active
  - run_convert(instance, convert_to **argv) - execute the conversion for the instance with the first rule that provide the conversion (see get_convert_from_to). 'from_to' is deducted from instance. 
  - get_convert_from_to() - get the possible conversion, return [calc UUID, from, to]

## Custom Filters
This module provides the ability to define custom filters and their construction. It includes the following classes:
* ```CustomFilterRegistryPoint```: This class is responsible for registering filters from a specific module. 
* ```CustomFilterWizardInterface```: This interface defines the implementation details of a custom filtering wizard.
It should be called in the apps.py file of the respective module (see example below) to enable filter construction for specific objects.
* ```CustomFilterWizardStorage```: This class provides a service that connects to the registered filter hub, allowing 
retrieval of the filter construction definition for specific objects.

To integrate this mechanism into an openIMIS module, follow these steps:
* Implement the CustomFilterWizardInterface from the core module
to output the filter construction definition for the chosen object.
* In the apps.py file of the module, add the following import statement: ```from core.custom_filters import CustomFilterRegistryPoint```.
* Invoke such example code somewhere in ready() method in apps.py file:
```
   # register custom filter
   from social_protection.custom_filters import BenefitPlanCustomFilterWizard, BeneficiaryCustomFilterWizard
   CustomFilterRegistryPoint.register_custom_filters(
       module_name=cls.name,
       custom_filter_class_list=[BenefitPlanCustomFilterWizard, BeneficiaryCustomFilterWizard]
   )
``` 
* After completing the above steps, the filter will be registered in the filter hub/storage and can be accessed 
by invoking the wizard hub service. Here's an example using the Django shell:
```
   from core.custom_filters.custom_filter_wizard_storage import CustomFilterWizardStorage
   CustomFilterWizardStorage.build_output_how_to_build_filter('social_protection', 'Beneficiary')
```

## Data Masking
Data masking in the application can be configured by defining masking classes in the data_masking.py file within the relevant business module. 
This guide provides a detailed explanation of how to configure data masking using classes and settings.

### Step-by-Step Configuration
#### 1. Define Masking Classes
* Create a data_masking.py file in your business module and define masking classes by inheriting from DataMaskAbs. 
Below there is an example from Individual module.
``` python
from core.data_masking import DataMaskAbs
from individual.apps import IndividualConfig

class IndividualMask(DataMaskAbs):
    masking_model = 'Individual'
    anon_fields = IndividualConfig.individual_mask_fields
    masking_enabled = IndividualConfig.individual_masking_enabled

class IndividualHistoryMask(DataMaskAbs):
    masking_model = 'HistoricalIndividual'
    anon_fields = IndividualConfig.individual_mask_fields
    masking_enabled = IndividualConfig.individual_masking_enabled
```
#### 2. Configure Settings in apps.py
* Ensure the relevant configuration is set in the apps.py file within the business module. This configuration includes enabling or disabling masking and defining which fields should be masked.
Example configuration in apps.py:
``` python
DEFAULT_CONFIG = {
    ...
    ...
    "individual_masking_enabled": True,
    "individual_mask_fields": [
        'json_ext.beneficiary_data_source',
        'json_ext.educated_level'
    ]
}

class IndividualConfig(AppConfig):
    name = 'individual'
    ...
    ...
    individual_mask_fields = None
    individual_masking_enabled = None
    ...
    ...
```

#### 3. Configuration Parameters
* `masking_enabled`: This parameter enables or disables the data masking functionality. It should be set to True to enable masking or False to disable it.
* `anon_fields`: This is an array of fields to be masked based on model names. When the model field is a JSON field, the proper evaluation of the expression is <model_json_field>.<chosen_field_to_be_masked>.

#### 4. Example Configuration Details
* `masking_enabled`: True or False
    - Setting this to True enables data masking.
    - Setting this to False disables data masking.
* `anon_fields`: List of fields to be masked.
     - Fields within JSON structures should be referenced using dot notation.
     - Example: ['first_name', 'json_ext.beneficiary_data_source', 'json_ext.educated_level']

#### 5. Register masking in apps.py
* Ensure the masking is applied by registration it in the apps.py file within the business module.
Example configuration in apps.py:
``` python
class IndividualConfig(AppConfig):
    name = 'individual'
    ...
    ...
    individual_mask_fields = None
    individual_masking_enabled = None
    ...
    ...
    def ready(self):
        from core.models import ModuleConfiguration
        
        cfg = ModuleConfiguration.get_or_default(self.name, DEFAULT_CONFIG)
        self.__load_config(cfg)
        self.__validate_individual_schema(cfg)
        self.__initialize_custom_filters()
        self._set_up_workflows()
        self.__register_masking_class()
    ...
    ...
    def __register_masking_class(cls):
        from individual.data_masking import IndividualMask, IndividualHistoryMask
        MaskingClassRegistryPoint.register_masking_class(
            masking_class_list=[IndividualMask(), IndividualHistoryMask()]
        )
    ...
    ...
```

### Summary
To configure data masking:
* Define masking classes in data_masking.py by inheriting from DataMaskAbs. 
* Set the masking configuration in apps.py including enabling/disabling masking and specifying fields to be masked.
* Remember to register data masking class in module - this activity must also be done in apps.py file. 
* Use dot notation for JSON fields in the anon_fields list.

### Granting Authority to See Masked Data
If someone wants to grant a role the authority to see masked data, follow these steps:
* Go to the openIMIS application.
* Navigate to `Administration` -> `Roles Management`.
* Select the role you want to grant the authority to see masked data.
* In the available permissions list, find `Core | Query Enable Viewing Masked Data`.
* Move this permission into chosen permissions.
* Save the role.

Now, users with this role will be able to see the original values of masked data even if they are marked as masked. To revert this option, simply move this permission from chosen permissions back to available permissions for the given role. 
This will make the data appear in the masked way again.

## Configuration options (can be changed via core.ModuleConfiguration)
* auto_provisioning_user_group: assigned user group when REMOTE_USER
  user is auto-provisioned(default: "user")
* calendar_package: the package from which to mount the calendar (default: "core")
* calendar_module: the module mounted as calendar (default:
  ".calendars.ad_calendar", pre-canned alternative:
  ".calendars.ne_calendar")
* datetime_package: the package from which to mount the datetime (default: "core")
* datetime_module: the module mounted as datetime (default:
  ".datetimes.ad_datetime", pre-canned alternative:
  ".datetimes.ne_datetime")
* shortstrfdate: short format date when printing to screen, in logs,...
  (default: "%d/%m/%Y")
* longstrfdate: short format date when printing to screen, in logs,...
  (default: "%a %d %B %Y")
* iso_raw_date: wherever iso date format is (true=)in 'local' calendar
  or (false=)gregorian calendar (default: "False", to keep valid iso
  dates for 30/02/2076 and the like)
* age_of_majority: (default: "18")
* async_mutations: wherever mutations are (true=) processed via message
  queuing or (false=) in interactive server process (default: "False")
* currency: Country currency (default: "$")
* gql_query_claim_admins_perms: required rights to call claim_admins GraphQL Query (default: `[]`)
* gql_query_roles_perms: required rights to call role, roleRight and modulesPermissions GraphQL Queries (default: ["152101"])
* gql_mutation_create_roles_perms: required rights to call createRole GraphQL Mutation (default: ["122002"])
* gql_mutation_update_roles_perms: required rights to call updateRole  GraphQL Mutation (default: ["122003"])
* gql_mutation_delete_roles_perms: required rights to call deleteRole GraphQL Mutation (default: ["152104"])
* gql_mutation_duplicate_roles_perms: required rights to call duplicateRole GraphQL Mutation (default: ["152105"])
* gql_mutation_reset_second_factor_perms: required rights to call resetUserSecondFactor GraphQL Mutation (default: ["121705"])

### Optional notification push

The notification inbox is always stored in the database and read through the
GraphQL `notifications` connection. Installations may enable the existing
Django Channels transport to send `notification.inbox.changed` invalidation
events. The event contains no notification or patient data; clients pull the
authorized GraphQL connection after receiving it. Set both assembly variables:

```env
WEBSOCKETS_ENABLED=true
NOTIFICATION_WEBSOCKET_ENABLED=true
```

If either option is disabled or the channel layer is unavailable, polling
continues to provide the complete inbox.

## openIMIS Modules Dependencies
N.A.
