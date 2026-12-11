import json
from unittest.mock import patch

import jwt
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.test import TestCase
from graphql_jwt.shortcuts import get_token
from rest_framework.exceptions import AuthenticationFailed

from core.apps import CoreConfig
from core.auth import decode, local_login, policy
from core.auth.basic import SecondFactorBasicAuthentication
from core.auth.login import (
    SECOND_FACTOR_REQUIRED,
    LocalLoginDisabled,
    SecondFactorError,
    authenticate_login,
)
from core.models import ModuleConfiguration, User
from core.models.openimis_graphql_test_case import openIMISGraphQLTestCase
from core.test_helpers import (
    create_test_interactive_user,
    create_test_role,
    create_test_technical_user,
)
from core.tests.test_second_factor import _code
from core.tests.test_second_factor_policy import (
    _basic_request,
    _enrol,
    _password,
    _request,
)


def _mode(value, second_factor_policy=policy.OPTIONAL):
    """Set the local-login mode for one test, the way CoreConfig.ready() does."""
    return patch.multiple(
        CoreConfig,
        local_login=value,
        second_factor_policy=second_factor_policy,
        second_factor_mandatory_roles=[],
    )


def _superuser(username, password):
    user = create_test_interactive_user(username=username, password=password)
    User.objects.filter(pk=user.pk).update(is_superuser=True)
    return User.objects.get(pk=user.pk)


class _Users:
    @classmethod
    def setUpTestData(cls):
        cls.password = _password()
        # A role of its own: with no roles the helper grants the admin role,
        # which makes the user a superuser - a break-glass account.
        cls.role = create_test_role(name="bgFieldAgent")
        cls.normal = create_test_interactive_user(
            username="bgNormal", password=cls.password, roles=[cls.role.id]
        )
        cls.admin = _superuser("bgAdmin", cls.password)
        cls.enrolled_admin = _superuser("bgAdminTotp", cls.password)
        cls.technical = create_test_technical_user(
            username="bgTech", password=cls.password
        )


class LocalLoginAllowedTest(_Users, TestCase):
    def test_enabled_lets_everyone_in(self):
        with _mode(local_login.ENABLED):
            self.assertTrue(local_login.allowed(self.normal))
            self.assertTrue(local_login.allowed(self.admin))

    def test_break_glass_lets_only_superusers_and_technical_users_in(self):
        with _mode(local_login.BREAK_GLASS):
            self.assertFalse(local_login.allowed(self.normal))
            self.assertTrue(local_login.allowed(self.admin))
            self.assertTrue(local_login.allowed(self.technical))

    def test_disabled_lets_only_technical_users_in(self):
        with _mode(local_login.DISABLED):
            self.assertFalse(local_login.allowed(self.normal))
            self.assertFalse(local_login.allowed(self.admin))
            self.assertTrue(local_login.allowed(self.technical))

    def test_loading_the_mode_leaves_the_policy_in_force_alone(self):
        # Reading local_login lazily must not re-apply the second-factor
        # policy: that reset a policy set since start (seen in
        # TokenAuthEnrolmentRequiredTest).
        with patch.multiple(
            CoreConfig, local_login=None, second_factor_policy=policy.MANDATORY
        ):
            local_login.mode()
            self.assertEqual(CoreConfig.second_factor_policy, policy.MANDATORY)

    def test_an_unknown_mode_is_refused_not_guessed(self):
        with _mode("open_sesame"):
            with self.assertRaises(ImproperlyConfigured):
                local_login.allowed(self.normal)


class BreakGlassLoginTest(_Users, TestCase):
    def test_a_normal_user_is_refused_after_the_password(self):
        with _mode(local_login.BREAK_GLASS):
            with self.assertRaises(LocalLoginDisabled) as raised:
                authenticate_login(_request(), "bgNormal", self.password)
        self.assertEqual(raised.exception.code, local_login.LOCAL_LOGIN_DISABLED)

    def test_a_wrong_password_answers_as_a_wrong_password(self):
        # The restriction is decided after the password, so it cannot be used
        # to tell restricted accounts from unknown ones.
        with _mode(local_login.BREAK_GLASS):
            with self.assertRaises(AuthenticationFailed):
                authenticate_login(_request(), "bgNormal", _password())

    def test_a_superuser_without_a_device_gets_in_with_a_warning(self):
        request = _request()
        with _mode(local_login.BREAK_GLASS, policy.MANDATORY):
            with self.assertLogs("core.auth.login", level="WARNING") as logs:
                user = authenticate_login(request, "bgAdmin", self.password)
        self.assertEqual(user.pk, self.admin.pk)
        self.assertEqual(
            request._openimis_login_warnings,
            [local_login.BREAK_GLASS_NO_SECOND_FACTOR],
        )
        self.assertTrue(any("Break-glass login by bgAdmin" in m for m in logs.output))

    def test_a_superuser_with_a_device_must_present_the_code(self):
        device = _enrol(self.enrolled_admin)
        with _mode(local_login.BREAK_GLASS):
            with self.assertRaises(SecondFactorError) as raised:
                authenticate_login(_request(), "bgAdminTotp", self.password)
            self.assertEqual(raised.exception.code, SECOND_FACTOR_REQUIRED)
            request = _request()
            user = authenticate_login(
                request, "bgAdminTotp", self.password, otp=_code(device)
            )
        self.assertEqual(user.pk, self.enrolled_admin.pk)
        self.assertIsNone(getattr(request, "_openimis_login_warnings", None))

    def test_enabled_mode_changes_nothing_for_a_superuser(self):
        request = _request()
        with _mode(local_login.ENABLED):
            authenticate_login(request, "bgAdmin", self.password)
        self.assertIsNone(getattr(request, "_openimis_login_warnings", None))


class BreakGlassBasicTest(_Users, TestCase):
    def test_basic_refuses_a_normal_user(self):
        with _mode(local_login.BREAK_GLASS):
            with self.assertRaises(AuthenticationFailed) as caught:
                SecondFactorBasicAuthentication().authenticate(
                    _basic_request("bgNormal", self.password)
                )
        self.assertEqual(str(caught.exception.detail), local_login.LOCAL_LOGIN_DISABLED)

    def test_basic_refuses_a_break_glass_account(self):
        # Basic can carry neither the warning nor a code.
        with _mode(local_login.BREAK_GLASS):
            with self.assertRaises(AuthenticationFailed):
                SecondFactorBasicAuthentication().authenticate(
                    _basic_request("bgAdmin", self.password)
                )

    def test_basic_still_admits_a_technical_user(self):
        with _mode(local_login.DISABLED):
            user, _auth = SecondFactorBasicAuthentication().authenticate(
                _basic_request("bgTech", self.password)
            )
        self.assertEqual(user.username, "bgTech")


class LocalTokenDecodeTest(_Users, TestCase):
    """The hybrid issuer: under break_glass the local issuer only vouches for
    the break-glass accounts, so tokens minted before the switch stop working."""

    def test_enabled_honours_every_local_token(self):
        token = get_token(self.normal)
        with _mode(local_login.ENABLED):
            self.assertEqual(decode(token)["username"], "bgNormal")

    def test_break_glass_refuses_a_normal_users_local_token(self):
        token = get_token(self.normal)
        with _mode(local_login.BREAK_GLASS):
            with self.assertRaises(jwt.InvalidTokenError):
                decode(token)

    def test_break_glass_honours_a_superusers_local_token(self):
        token = get_token(self.admin)
        with _mode(local_login.BREAK_GLASS):
            self.assertEqual(decode(token)["username"], "bgAdmin")

    def test_disabled_refuses_a_superusers_local_token(self):
        token = get_token(self.admin)
        with _mode(local_login.DISABLED):
            with self.assertRaises(jwt.InvalidTokenError):
                decode(token)


TOKEN_AUTH = """
    mutation login($username: String!, $password: String!) {
        tokenAuth(username: $username, password: $password) { token warnings }
    }
"""


class TokenAuthBreakGlassTest(openIMISGraphQLTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.password = _password()
        role = create_test_role(name="bgGqlFieldAgent")
        create_test_interactive_user(
            username="bgGqlNormal", password=cls.password, roles=[role.id]
        )
        _superuser("bgGqlAdmin", cls.password)

    def _login(self, username):
        response = self.query(
            TOKEN_AUTH, variables={"username": username, "password": self.password}
        )
        self.assertEqual(response.status_code, 200)
        return json.loads(response.content)

    def test_the_warning_reaches_the_client(self):
        with _mode(local_login.BREAK_GLASS):
            content = self._login("bgGqlAdmin")
        self.assertNotIn("errors", content)
        self.assertEqual(
            content["data"]["tokenAuth"]["warnings"],
            [local_login.BREAK_GLASS_NO_SECOND_FACTOR],
        )

    def test_a_normal_user_is_told_local_login_is_disabled(self):
        with _mode(local_login.BREAK_GLASS):
            content = self._login("bgGqlNormal")
        self.assertEqual(
            content["errors"][0]["message"], local_login.LOCAL_LOGIN_DISABLED
        )
        self.assertIsNone(content["data"]["tokenAuth"])

    def test_an_ordinary_login_has_no_warnings(self):
        with _mode(local_login.ENABLED):
            content = self._login("bgGqlNormal")
        self.assertIsNone(content["data"]["tokenAuth"]["warnings"])


class LocalLoginConfigurationTest(TestCase):
    def _row(self, **cfg):
        return ModuleConfiguration(
            module="core", layer="be", version="1", config=json.dumps(cfg)
        )

    def test_an_unknown_mode_is_refused_on_save(self):
        with self.assertRaises(ValidationError):
            local_login.validate_configuration(self._row(local_login="sometimes"))

    def test_every_documented_mode_is_accepted(self):
        for value in local_login.MODES:
            local_login.validate_configuration(self._row(local_login=value))

    def test_policy_configure_applies_the_mode(self):
        for name in ("local_login", "second_factor_policy", "second_factor_mandatory_roles"):
            self.addCleanup(setattr, CoreConfig, name, getattr(CoreConfig, name))
        cfg = {
            "second_factor_policy": policy.OPTIONAL,
            "second_factor_mandatory_roles": [],
            "local_login": local_login.BREAK_GLASS,
        }
        policy.configure(cfg)
        self.assertEqual(CoreConfig.local_login, local_login.BREAK_GLASS)
