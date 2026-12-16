"""Self-service password reset: no token in the logs, and the switch that turns it off.

`allow_self_service_password_reset` (core module configuration, default True)
closes `resetPassword` and the token path of `setPassword`. Administrator-issued
changes (`change_user_password`) are not affected.
"""
import logging
from types import SimpleNamespace
from unittest import mock

from django.core import mail
from django.test import TestCase, override_settings
from django.test.client import RequestFactory

from core.apps import CoreConfig, config_bool
from core.schema import ResetPasswordMutation, SetPasswordMutation
from core.services import userServices
from core.services.userServices import (
    SelfServicePasswordResetDisabled,
    change_user_password,
    reset_user_password,
    set_user_password,
)
from core.test_helpers import create_test_interactive_user

KNOWN_TOKEN = "reset-token-4f1c9a"
PASSWORD = "Old-Passw0rd!x"
NEW_PASSWORD = "New-Passw0rd!y"


class SwitchMixin:
    def set_switch(self, value):
        patcher = mock.patch.object(CoreConfig, "allow_self_service_password_reset", value)
        patcher.start()
        self.addCleanup(patcher.stop)


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class PasswordResetTokenNotLoggedTest(SwitchMixin, TestCase):
    username = "pwreset_log_user"

    @classmethod
    def setUpTestData(cls):
        cls.i_user = create_test_interactive_user(
            username=cls.username,
            password=PASSWORD,
            custom_props={"email": "pwreset_log_user@example.org"},
        )

    def setUp(self):
        self.set_switch(True)
        self.request = RequestFactory().get("/")

    def test_reset_never_logs_the_token(self):
        with mock.patch.object(
            userServices.default_token_generator, "make_token", return_value=KNOWN_TOKEN
        ), self.assertLogs(userServices.logger, level=logging.DEBUG) as logs:
            reset_user_password(self.request, self.username)

        # the email still carries the token: only the logs lose it
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(KNOWN_TOKEN, mail.outbox[0].body)
        for line in logs.output:
            self.assertNotIn(KNOWN_TOKEN, line)
        for record in logs.records:
            self.assertNotIn(KNOWN_TOKEN, record.getMessage())

    def test_reset_logs_nothing_with_the_token_on_the_root_logger(self):
        with mock.patch.object(
            userServices.default_token_generator, "make_token", return_value=KNOWN_TOKEN
        ), self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger("core.tests.password_reset").debug("marker")
            reset_user_password(self.request, self.username)
        for record in logs.records:
            self.assertNotIn(KNOWN_TOKEN, record.getMessage())


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class SelfServicePasswordResetSwitchTest(SwitchMixin, TestCase):
    username = "pwreset_switch_user"

    @classmethod
    def setUpTestData(cls):
        cls.i_user = create_test_interactive_user(
            username=cls.username,
            password=PASSWORD,
            custom_props={"email": "pwreset_switch_user@example.org"},
        )
        cls.admin = create_test_interactive_user(username="pwreset_switch_admin")

    def setUp(self):
        self.request = RequestFactory().get("/")

    def core_user(self, username=None):
        from core.models import User

        return User.objects.get(username=username or self.username)

    def info(self):
        return SimpleNamespace(context=self.request)

    # --- default: open, as before --------------------------------------------

    def test_default_is_enabled(self):
        from core.apps import DEFAULT_CFG

        self.assertIs(DEFAULT_CFG["allow_self_service_password_reset"], True)

    def test_enabled_reset_sends_mail_and_token_sets_password(self):
        self.set_switch(True)
        with mock.patch.object(
            userServices.default_token_generator, "make_token", return_value=KNOWN_TOKEN
        ):
            reset_user_password(self.request, self.username)
        self.assertEqual(len(mail.outbox), 1)

        user = self.core_user()
        with mock.patch.object(
            userServices.default_token_generator, "check_token", return_value=True
        ):
            set_user_password(self.request, self.username, KNOWN_TOKEN, NEW_PASSWORD)
        self.assertTrue(self.core_user().check_password(NEW_PASSWORD))
        self.assertIsNotNone(user)

    # --- disabled ------------------------------------------------------------

    def test_disabled_reset_refuses_and_sends_nothing(self):
        self.set_switch(False)
        with self.assertRaises(SelfServicePasswordResetDisabled):
            reset_user_password(self.request, self.username)
        self.assertEqual(len(mail.outbox), 0)

    def test_disabled_reset_refuses_before_any_account_lookup(self):
        self.set_switch(False)
        with mock.patch.object(userServices.User.objects, "filter") as lookup:
            with self.assertRaises(SelfServicePasswordResetDisabled):
                reset_user_password(self.request, "no_such_user_anywhere")
        lookup.assert_not_called()

    def test_disabled_mutation_answers_the_same_for_known_and_unknown_accounts(self):
        self.set_switch(False)
        known = ResetPasswordMutation.mutate_and_get_payload(
            None, self.info(), username=self.username)
        unknown = ResetPasswordMutation.mutate_and_get_payload(
            None, self.info(), username="no_such_user_anywhere")
        self.assertFalse(known.success)
        self.assertEqual((known.success, str(known.error)), (unknown.success, str(unknown.error)))
        self.assertEqual(len(mail.outbox), 0)

    def test_disabled_token_path_refuses_even_with_a_valid_token(self):
        self.set_switch(False)
        with mock.patch.object(
            userServices.default_token_generator, "check_token", return_value=True
        ) as check:
            with self.assertRaises(SelfServicePasswordResetDisabled):
                set_user_password(self.request, self.username, KNOWN_TOKEN, NEW_PASSWORD)
        check.assert_not_called()
        self.assertTrue(self.core_user().check_password(PASSWORD))

    def test_disabled_set_password_mutation_same_answer_for_known_and_unknown(self):
        self.set_switch(False)
        with mock.patch("core.schema.check_lockout"), mock.patch(
            "core.schema.log_reset_password_attempt"
        ):
            known = SetPasswordMutation.mutate_and_get_payload(
                None, self.info(), username=self.username, token=KNOWN_TOKEN,
                new_password=NEW_PASSWORD)
            unknown = SetPasswordMutation.mutate_and_get_payload(
                None, self.info(), username="no_such_user_anywhere", token=KNOWN_TOKEN,
                new_password=NEW_PASSWORD)
        self.assertFalse(known.success)
        self.assertEqual((known.success, str(known.error)), (unknown.success, str(unknown.error)))
        self.assertTrue(self.core_user().check_password(PASSWORD))

    def test_disabled_does_not_affect_admin_password_change(self):
        self.set_switch(False)
        admin = self.core_user("pwreset_switch_admin")
        change_user_password(
            admin, username_to_update=self.username, new_password=NEW_PASSWORD)
        self.assertTrue(self.core_user().check_password(NEW_PASSWORD))

    def test_disabled_does_not_affect_own_password_change(self):
        self.set_switch(False)
        change_user_password(
            self.core_user(), old_password=PASSWORD, new_password=NEW_PASSWORD)
        self.assertTrue(self.core_user().check_password(NEW_PASSWORD))


class ConfigBoolTest(TestCase):
    def test_parses_strings_saved_in_module_configuration(self):
        self.assertIs(config_bool("False"), False)
        self.assertIs(config_bool("false"), False)
        self.assertIs(config_bool("True"), True)
        self.assertIs(config_bool(False), False)
        self.assertIs(config_bool(True), True)

    def test_none_gives_the_default(self):
        self.assertIs(config_bool(None, default=True), True)
        self.assertIs(config_bool(None, default=False), False)

    def test_unreadable_value_gives_the_default(self):
        with self.assertLogs("core.apps", level="WARNING"):
            self.assertIs(config_bool("maybe", default=True), True)
