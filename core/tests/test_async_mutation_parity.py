"""The async worker runs a mutation the way the synchronous path does.

Two gaps used to separate them:

- the worker never sent `signal_mutation_module_after_mutating`, so a receiver
  connected to it (a module linking the mutated object to something else, a
  notification, ...) silently did nothing once `core.async_mutations` was on,
  which it is by default in PROD;
- the worker passed `mutation_extensions` on to `async_mutate`, while the request
  path pops it, so a mutation building its model from `**data` (createRole,
  createProduct, ...) failed under async mutations as soon as a client sent
  `mutationExtensions`.

Both paths now go through `OpenIMISMutation.run_mutation`.
"""

import json
import uuid
from unittest.mock import patch

import core
from core.models import MutationLog, Role
from core.models.openimis_graphql_test_case import openIMISGraphQLTestCase, BaseTestContext
from core.schema import (
    CreateRoleMutation,
    signal_mutation_module_after_mutating,
    signal_mutation_module_before_mutating,
)
from core.tasks import openimis_mutation_async
from core.test_helpers import create_test_interactive_user

CREATE_ROLE = """
mutation ($input: CreateRoleMutationInput!) {
  createRole(input: $input) {
    clientMutationId
    internalId
  }
}
"""

SIGNAL_KWARGS = {
    "signal",  # added by django to every receiver call
    "mutation_log_id",
    "data",
    "user",
    "mutation_module",
    "mutation_class",
    "error_messages",
}


class AsyncMutationParityTest(openIMISGraphQLTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.admin = create_test_interactive_user(username="async_parity_admin")
        cls.admin_token = BaseTestContext(user=cls.admin).get_jwt()
        cls.no_rights = create_test_interactive_user(
            username="async_parity_norights", roles=[], custom_props={"is_superuser": False}
        )

    def setUp(self):
        super().setUp()
        self.events = []
        signal_mutation_module_before_mutating["core"].connect(
            self._before, sender=CreateRoleMutation, weak=False
        )
        signal_mutation_module_after_mutating["core"].connect(
            self._after, sender=CreateRoleMutation, weak=False
        )

    def tearDown(self):
        signal_mutation_module_before_mutating["core"].disconnect(
            self._before, sender=CreateRoleMutation
        )
        signal_mutation_module_after_mutating["core"].disconnect(
            self._after, sender=CreateRoleMutation
        )
        super().tearDown()

    def _before(self, sender, **kwargs):
        self.events.append(("before", kwargs))
        return []

    def _after(self, sender, **kwargs):
        self.events.append(("after", kwargs))
        return []

    def _after_calls(self):
        return [kwargs for name, kwargs in self.events if name == "after"]

    @staticmethod
    def _name():
        return f"Parity{uuid.uuid4().hex[:8]}"

    def _role_input(self, name, extensions=None):
        payload = {"name": name, "is_system": False, "is_blocked": False}
        if extensions is not None:
            payload["mutation_extensions"] = extensions
        return payload

    def _queue_log(self, user, payload):
        """What the request stores before queueing the job (json_content)."""
        return MutationLog.objects.create(json_content=json.dumps(payload), user_id=user.id)

    def _create_role_sync(self, name, extensions=None):
        variables = {
            "input": {
                "name": name,
                "isSystem": False,
                "isBlocked": False,
                "clientMutationId": str(uuid.uuid4()),
            }
        }
        if extensions is not None:
            variables["input"]["mutationExtensions"] = json.dumps(extensions)
        with patch.object(core, "async_mutations", False):
            return self.query(
                CREATE_ROLE,
                variables=variables,
                headers={"HTTP_AUTHORIZATION": f"Bearer {self.admin_token}"},
            )

    # --- after_mutating -------------------------------------------------------

    def test_worker_sends_after_mutating(self):
        name = self._name()
        log = self._queue_log(self.admin, self._role_input(name))

        openimis_mutation_async(log.id, "core", "CreateRoleMutation")

        log.refresh_from_db()
        self.assertEqual(MutationLog.SUCCESS, log.status, log.error)
        calls = self._after_calls()
        self.assertEqual(1, len(calls), "the worker must send after_mutating once")
        call = calls[0]
        self.assertEqual(log.id, call["mutation_log_id"])
        self.assertEqual("core", call["mutation_module"])
        self.assertEqual("CreateRoleMutation", call["mutation_class"])
        self.assertEqual(self.admin.id, call["user"].id)
        self.assertEqual(name, call["data"]["name"])
        self.assertFalse(call["error_messages"])

    def test_worker_and_request_send_the_same_signals_with_the_same_arguments(self):
        self._create_role_sync(self._name())
        sync_events = [(name, set(kwargs)) for name, kwargs in self.events]
        self.events.clear()

        log = self._queue_log(self.admin, self._role_input(self._name()))
        openimis_mutation_async(log.id, "core", "CreateRoleMutation")
        worker_events = [(name, set(kwargs)) for name, kwargs in self.events]

        self.assertEqual(["before", "after"], [name for name, _ in sync_events])
        self.assertEqual(sync_events, worker_events)
        self.assertEqual(SIGNAL_KWARGS, dict(worker_events)["after"])

    def test_worker_sends_after_mutating_after_the_outcome_is_recorded(self):
        statuses = []

        def record_status(sender, **kwargs):
            statuses.append(MutationLog.objects.get(id=kwargs["mutation_log_id"]).status)
            return []

        signal_mutation_module_after_mutating["core"].connect(
            record_status, sender=CreateRoleMutation, weak=False
        )
        self.addCleanup(
            signal_mutation_module_after_mutating["core"].disconnect,
            record_status,
            sender=CreateRoleMutation,
        )
        log = self._queue_log(self.admin, self._role_input(self._name()))

        openimis_mutation_async(log.id, "core", "CreateRoleMutation")

        self.assertEqual([MutationLog.SUCCESS], statuses)

    def test_worker_sends_after_mutating_with_the_errors_of_a_refused_mutation(self):
        name = self._name()
        log = self._queue_log(self.no_rights, self._role_input(name))

        openimis_mutation_async(log.id, "core", "CreateRoleMutation")

        log.refresh_from_db()
        self.assertEqual(MutationLog.ERROR, log.status)
        self.assertFalse(Role.objects.filter(name=name).exists())
        calls = self._after_calls()
        self.assertEqual(1, len(calls))
        self.assertTrue(calls[0]["error_messages"])

    def test_worker_sends_after_mutating_when_async_mutate_raises(self):
        log = self._queue_log(self.admin, self._role_input(self._name()))

        with patch.object(CreateRoleMutation, "async_mutate", side_effect=RuntimeError("boom")):
            openimis_mutation_async(log.id, "core", "CreateRoleMutation")

        log.refresh_from_db()
        self.assertEqual(MutationLog.ERROR, log.status)
        self.assertNotIn("boom", log.error or "", "exception details must not reach the client")
        calls = self._after_calls()
        self.assertEqual(1, len(calls))
        self.assertEqual(
            [{"message": "The mutation threw a RuntimeError"}], calls[0]["error_messages"]
        )

    # --- mutation_extensions --------------------------------------------------

    def test_worker_does_not_pass_mutation_extensions_to_async_mutate(self):
        name = self._name()
        extensions = {"program": {"ids": [1, 2]}}
        log = self._queue_log(self.admin, self._role_input(name, extensions))

        with patch.object(
            CreateRoleMutation, "async_mutate", wraps=CreateRoleMutation.async_mutate
        ) as async_mutate:
            openimis_mutation_async(log.id, "core", "CreateRoleMutation")

        log.refresh_from_db()
        self.assertEqual(MutationLog.SUCCESS, log.status, log.error)
        self.assertTrue(Role.objects.filter(name=name).exists())
        self.assertNotIn("mutation_extensions", async_mutate.call_args.kwargs)

    def test_worker_still_gives_mutation_extensions_to_the_receivers(self):
        extensions = {"program": {"ids": [1, 2]}}
        log = self._queue_log(self.admin, self._role_input(self._name(), extensions))

        openimis_mutation_async(log.id, "core", "CreateRoleMutation")

        for name, kwargs in self.events:
            self.assertEqual(extensions, kwargs["data"].get("mutation_extensions"), name)

    def test_request_and_worker_agree_on_mutation_extensions(self):
        extensions = {"program": {"ids": [3]}}
        sync_name = self._name()
        self._create_role_sync(sync_name, extensions)
        self.assertTrue(Role.objects.filter(name=sync_name).exists())
        sync_after = self._after_calls()[0]["data"]["mutation_extensions"]
        self.events.clear()

        worker_name = self._name()
        log = self._queue_log(self.admin, self._role_input(worker_name, extensions))
        openimis_mutation_async(log.id, "core", "CreateRoleMutation")

        self.assertTrue(Role.objects.filter(name=worker_name).exists())
        worker_after = self._after_calls()[0]["data"]["mutation_extensions"]
        self.assertEqual(sync_after, worker_after)
