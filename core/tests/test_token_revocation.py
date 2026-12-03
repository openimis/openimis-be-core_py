from io import StringIO
from time import time
from unittest.mock import patch

import jwt
from django.conf import settings
from django.core.management import call_command
from django.test import TestCase
from graphql_jwt.shortcuts import get_token

from core.auth import decode
from core.models import InteractiveUser, User
from core.models.user import TokenRevocation
from core.test_helpers import create_test_interactive_user, create_test_technical_user


class TokenRevocationTest(TestCase):
    def setUp(self):
        self.user = create_test_interactive_user(username="token_revocation_test")
        self.graphql_url = f"/{settings.SITE_ROOT()}graphql"
        self.current_user_url = f"/{settings.SITE_ROOT()}core/users/current_user/"

    def _graphql(self, query, variables=None, token=None):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}
        return self.client.post(
            self.graphql_url,
            {"query": query, "variables": variables or {}},
            content_type="application/json",
            **headers,
        ).json()

    def _current_user(self, token):
        return self.client.get(
            self.current_user_url, HTTP_AUTHORIZATION=f"Bearer {token}"
        )

    def _logout(self, token):
        response = self._graphql("mutation { logout { success } }", token=token)
        self.assertEqual(response, {"data": {"logout": {"success": True}}})

    def _refresh(self, token):
        return self._graphql(
            "mutation($token: String!) { refreshToken(token: $token) { token } }",
            {"token": token},
        )

    def test_logout_separates_two_logins_created_in_the_same_second(self):
        issued = int(time()) - 1
        TokenRevocation.objects.filter(user=self.user).update(not_before=issued - 1)
        with patch("core.auth.encode.time", return_value=issued):
            first = get_token(self.user)
            second = get_token(self.user)
        first_payload = decode(first)
        second_payload = decode(second)
        self.assertEqual(first_payload["iat"], second_payload["iat"])
        self.assertNotEqual(first_payload["sid"], second_payload["sid"])

        self._logout(first)

        self.assertEqual(self._current_user(first).status_code, 401)
        self.assertEqual(self._current_user(second).status_code, 200)

    def test_logout_ends_the_login_and_each_refresh_of_it(self):
        initial = get_token(self.user)
        first_refresh = self._refresh(initial)["data"]["refreshToken"]["token"]
        latest = self._refresh(first_refresh)["data"]["refreshToken"]["token"]
        for token in (first_refresh, latest):
            self.assertEqual(decode(initial)["sid"], decode(token)["sid"])

        self._logout(latest)

        for token in (initial, first_refresh, latest):
            self.assertEqual(self._current_user(token).status_code, 401)
            self.assertIn("errors", self._refresh(token))

    def test_revocation_survives_a_stale_profile_save_and_a_warm_user_cache(self):
        stale = InteractiveUser.objects.all().get(pk=self.user.i_user_id)
        token = get_token(self.user)
        with patch.object(User, "USE_CACHE", True), patch.object(InteractiveUser, "USE_CACHE", True):
            self.assertEqual(self._current_user(token).status_code, 200)
            self._logout(token)
            stale.json_ext = {"default_rows_per_page": 20}
            stale.save()
            self.assertEqual(self._current_user(token).status_code, 401)

    def test_logout_ignores_invalid_tokens(self):
        token = get_token(self.user)
        self._logout("invalid")
        self.assertEqual(self._current_user(token).status_code, 200)

    def test_management_command_revokes_a_technical_users_access_and_refresh(self):
        user = create_test_technical_user(username="technical_logout")
        token = get_token(user)
        output = StringIO()

        call_command("revoke_user_tokens", user.username, stdout=output)

        self.assertIn(user.username, output.getvalue())
        with self.assertRaises(jwt.InvalidTokenError):
            decode(token)
        self.assertIn("errors", self._refresh(token))
        self.assertEqual(decode(get_token(user))["username"], user.username)
