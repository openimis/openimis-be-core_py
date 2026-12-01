"""Access tokens must stop working once revoked (OP-3372).

Logging out used to answer success while the JWT presented stayed valid for
the rest of its 24 h lifetime. Now:

  * logout revokes the token it was called with, and only that one;
  * a password change, or a forced revocation, revokes every token the user
    was issued so far, but not the ones issued afterwards.

The state is kept in the user's json_ext, so there is no table to inspect:
the tests check behaviour, plus the few properties of the stored state that
keep it small.
"""
import json
import time
from unittest import mock

from django.conf import settings
from django.core.management import call_command
from django.test import RequestFactory, TestCase
from graphql_jwt.shortcuts import get_token

from core import token_revocation
from core.jwt import jwt_decode_user_key
from core.models import InteractiveUser
from core.schema import LogoutMutation
from core.services.userServices import change_user_password
from core.test_helpers import create_test_interactive_user
from core.token_revocation import (
    JSON_EXT_KEY,
    is_token_revoked,
    revoke_token,
    revoke_user_tokens,
)


class TokenRevocationTest(TestCase):
    PASSWORD = "Test-password-123"

    def setUp(self):
        self.user = create_test_interactive_user(
            username="token_revocation_test", password=self.PASSWORD
        )
        self.graphql_url = "/%sgraphql" % settings.SITE_ROOT()
        self.current_user_url = "/%score/users/current_user/" % settings.SITE_ROOT()

    def _token(self):
        return get_token(self.user)

    def _state(self):
        json_ext = (
            InteractiveUser.objects.get_queryset()
            .filter(pk=self.user.i_user.pk)
            .values_list("json_ext", flat=True)
            .first()
        )
        return (json_ext or {}).get(JSON_EXT_KEY, {})

    def _current_user(self, token):
        return self.client.get(
            self.current_user_url, HTTP_AUTHORIZATION=f"Bearer {token}"
        )

    def _logout(self, token):
        return self.client.post(
            self.graphql_url,
            data=json.dumps({"query": "mutation { logout { success } }"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

    def _assert_accepted(self, token):
        self.assertEqual(jwt_decode_user_key(token)["username"], self.user.username)
        self.assertEqual(self._current_user(token).status_code, 200)

    def _assert_rejected(self, token):
        with self.assertRaises(Exception):
            jwt_decode_user_key(token)
        self.assertIn(self._current_user(token).status_code, (401, 403))

    def test_token_works_before_logout(self):
        self._assert_accepted(self._token())

    def test_logout_revokes_the_presented_token(self):
        token = self._token()
        response = self._logout(token)
        self.assertTrue(response.json()["data"]["logout"]["success"])
        self._assert_rejected(token)

    def test_logout_leaves_other_logins_of_the_user_working(self):
        """Logging out on one device does not log the user out everywhere."""
        other = self._token()
        # A login is identified by origIat, which has one-second resolution.
        time.sleep(1.1)
        token = self._token()
        self._logout(token)
        self._assert_rejected(token)
        self._assert_accepted(other)

    def _refresh(self, token):
        response = self.client.post(
            self.graphql_url,
            data=json.dumps(
                {
                    "query": "mutation($t: String!) { refreshToken(token: $t) { token } }",
                    "variables": {"t": token},
                }
            ),
            content_type="application/json",
        )
        return response.json()["data"]["refreshToken"]["token"]

    def test_logout_revokes_the_tokens_refreshed_before_it(self):
        """The front end refreshes every few minutes; each refresh leaves the
        previous token valid. Logging out with the latest one must also reject
        the earlier ones of the same login, e.g. a copy taken before."""
        first = self._token()
        time.sleep(1.1)
        second = self._refresh(first)
        time.sleep(1.1)
        latest = self._refresh(second)
        self.assertEqual(len({first, second, latest}), 3)
        for token in (first, second, latest):
            self._assert_accepted(token)

        self._logout(latest)

        for token in (first, second, latest):
            self._assert_rejected(token)
        self.assertEqual(len(self._state()["sessions"]), 1)

    def test_revoked_token_cannot_be_refreshed(self):
        token = self._token()
        self._logout(token)
        response = self.client.post(
            self.graphql_url,
            data=json.dumps(
                {
                    "query": "mutation($t: String!) { refreshToken(token: $t) { token } }",
                    "variables": {"t": token},
                }
            ),
            content_type="application/json",
        )
        body = response.json()
        self.assertTrue(body.get("errors"))
        self.assertFalse((body.get("data") or {}).get("refreshToken"))

    def test_logout_with_an_invalid_token_records_nothing(self):
        """Only a token that decodes may write revocation state.

        Called directly: whether the GraphQL layer lets an invalid token reach
        logout at all depends on JWT_ALLOW_ANY_CLASSES in the deployment.
        """
        for token in ("not-a-jwt", self._token()[:-4] + "AAAA"):
            with self.subTest(token=token[:12]):
                request = RequestFactory().post(
                    self.graphql_url, HTTP_AUTHORIZATION=f"Bearer {token}"
                )
                LogoutMutation._revoke_access_token(request)
        self.assertEqual(self._state(), {})

    def test_revoke_user_tokens_revokes_earlier_tokens_only(self):
        token = self._token()
        # nbf has one-second resolution; a new login must land in a later second.
        time.sleep(1.1)
        self.assertTrue(revoke_user_tokens(self.user.username))
        time.sleep(1.1)
        self._assert_rejected(token)
        self._assert_accepted(self._token())

    def test_password_change_revokes_outstanding_tokens(self):
        token = self._token()
        time.sleep(1.1)
        change_user_password(
            self.user, old_password=self.PASSWORD, new_password="New-password-456"
        )
        self.assertIn("revoked_before", self._state())
        self._assert_rejected(token)

    def test_forced_revocation_command(self):
        token = self._token()
        time.sleep(1.1)
        call_command("revoke_user_tokens", self.user.username)
        self._assert_rejected(token)

    def test_revocation_does_not_create_a_history_row(self):
        history = InteractiveUser.history.filter(id=self.user.i_user.pk).count()
        self._logout(self._token())
        self.assertEqual(
            InteractiveUser.history.filter(id=self.user.i_user.pk).count(), history
        )

    def test_other_json_ext_content_is_kept(self):
        InteractiveUser.objects.get_queryset().filter(pk=self.user.i_user.pk).update(
            json_ext={"default_rows_per_page": 50}
        )
        self._logout(self._token())
        json_ext = (
            InteractiveUser.objects.get_queryset()
            .filter(pk=self.user.i_user.pk)
            .values_list("json_ext", flat=True)
            .first()
        )
        self.assertEqual(json_ext["default_rows_per_page"], 50)
        self.assertIn(JSON_EXT_KEY, json_ext)

    def test_expired_entries_are_pruned(self):
        now = int(time.time())
        revoke_token({"jti": "old", "username": self.user.username, "exp": now - 3600})
        revoke_token({"jti": "new", "username": self.user.username, "exp": now + 3600})
        self.assertEqual(set(self._state()["jti"]), {"new"})

    def test_revoking_everything_drops_the_single_entries(self):
        revoke_token({"jti": "a", "username": self.user.username, "exp": int(time.time()) + 60})
        revoke_user_tokens(self.user.username)
        state = self._state()
        self.assertNotIn("jti", state)
        self.assertIn("revoked_before", state)

    def test_too_many_entries_fold_into_a_revocation_of_everything(self):
        exp = int(time.time()) + 3600
        with mock.patch.object(token_revocation, "MAX_REVOKED_JTIS", 2):
            for jti in ("a", "b", "c"):
                revoke_token({"jti": jti, "username": self.user.username, "exp": exp})
        state = self._state()
        self.assertLessEqual(len(state.get("jti", {})), 2)
        # Folded, not dropped: the folded tokens are still revoked.
        i_user = InteractiveUser.objects.get_queryset().get(pk=self.user.i_user.pk)
        for jti in ("a", "b"):
            self.assertTrue(
                is_token_revoked(
                    {"jti": jti, "username": self.user.username, "nbf": int(time.time()) - 5},
                    i_user,
                )
            )

    def test_token_without_jti_is_not_revocable_by_id(self):
        self.assertFalse(revoke_token({"username": self.user.username}))

    def test_unknown_user_is_not_revocable(self):
        self.assertFalse(revoke_user_tokens("no_such_user_op3372"))
