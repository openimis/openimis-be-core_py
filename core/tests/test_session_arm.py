from calendar import timegm
from datetime import datetime
from secrets import token_hex
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import HASH_SESSION_KEY, SESSION_KEY, get_user
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from core.models import InteractiveUser, User, UserRole
from core.models.openimis_graphql_test_case import (
    BaseTestContext,
    openIMISGraphQLTestCase,
)
from core.models.user import TokenRevocation
from core.services import open_admin_session, sign_out_everywhere, user_authentication
from core.test_helpers import (
    create_test_interactive_user,
    create_test_role,
    create_test_technical_user,
)

# force_login otherwise picks the first backend exposing get_user, which here is
# not the one login() uses - AxesStandaloneBackend has none.
MODEL_BACKEND = "django.contrib.auth.backends.ModelBackend"


def _now():
    return timegm(datetime.utcnow().utctimetuple())


def _set_not_before(user, value):
    TokenRevocation.objects.update_or_create(user=user, defaults={"not_before": value})


def _password():
    """Generated, so no password-shaped literal ends up in the repository."""
    return token_hex(16) + "Aa1!"


def _request():
    """A request with a real, empty session - what `login()` needs."""
    request = RequestFactory().post("/api/graphql")
    SessionMiddleware(lambda r: None).process_request(request)
    return request


class OpenAdminSessionTest(TestCase):
    """Password verification and session creation have to be separable, so a
    second factor can sit between them.
    """

    @classmethod
    def setUpTestData(cls):
        cls.password = _password()
        cls.user = create_test_interactive_user(
            username="sessionArmStaff", password=cls.password
        )

    def test_authenticating_a_staff_user_opens_no_session(self):
        request = _request()

        user = user_authentication(request, self.user.username, self.password)

        # Or a non-staff user would pass this for the wrong reason.
        self.assertTrue(user.is_staff)
        self.assertNotIn(SESSION_KEY, request.session)

    def test_open_admin_session_opens_one_for_a_staff_user(self):
        request = _request()
        user = user_authentication(request, self.user.username, self.password)

        self.assertTrue(open_admin_session(request, user))

        self.assertEqual(str(request.session[SESSION_KEY]), str(user.id))


class GraphQLSessionArmTest(openIMISGraphQLTestCase):
    """The GraphQL half of the session arm: a session alone must not authenticate
    a query. `languages` is the probe because its resolver raises
    AuthenticationRequired, which the view maps to 401.
    """

    PROBE = "query { languages { name } }"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = create_test_interactive_user(
            username="sessionArmGql", password=_password()
        )

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user, backend=MODEL_BACKEND)

    def test_a_session_alone_is_refused(self):
        response = self.query(self.PROBE)

        self.assertEqual(response.status_code, 401)

    @override_settings(
        GRAPHQL_JWT={**settings.GRAPHQL_JWT, "JWT_ALLOW_ARGUMENT": True}
    )
    def test_a_session_alone_is_refused_with_token_arguments_enabled(self):
        response = self.query(self.PROBE)

        self.assertEqual(response.status_code, 401)

    def test_a_revoked_token_is_refused_even_next_to_a_session(self):
        # Does not isolate the middleware - the not-before also invalidates the
        # session hash, so this passes with the middleware reverted. The test
        # below is the one that pins it.
        token = BaseTestContext(user=self.user).get_jwt()
        _set_not_before(self.user, _now() + 60)

        response = self.query(
            self.PROBE, headers={"HTTP_AUTHORIZATION": f"Bearer {token}"}
        )

        self.assertEqual(response.status_code, 401)

    def test_an_unusable_token_is_refused_rather_than_ignored(self):
        # Rejected for a reason no revocation touches, so the session stays
        # valid and only the middleware can produce this 401.
        self.client.cookies["JWT"] = "not-a-token"

        response = self.query(self.PROBE)

        self.assertEqual(response.status_code, 401)

    def test_a_valid_token_still_authenticates_next_to_a_session(self):
        token = BaseTestContext(user=self.user).get_jwt()

        response = self.query(
            self.PROBE, headers={"HTTP_AUTHORIZATION": f"Bearer {token}"}
        )

        self.assertResponseNoErrors(response)

    def test_a_jwt_can_impersonate_with_a_django_session_present(self):
        target = create_test_interactive_user(username="sessionArmTarget", roles=[])
        token = BaseTestContext(user=self.user).get_jwt()

        with patch("core.schema.sign_out_everywhere") as sign_out:
            response = self.query(
                "mutation { signOutEverywhere(input: {}) { success } }",
                headers={
                    "HTTP_AUTHORIZATION": f"Bearer {token}",
                    "HTTP_X_IMPERSONATE_USER": str(target.pk),
                },
            )

        self.assertResponseNoErrors(response)
        sign_out.assert_called_once_with(target, username_to_sign_out=None)


class SessionAuthHashTest(TestCase):
    """What moves the hash, and what must not."""

    @classmethod
    def setUpTestData(cls):
        cls.password = _password()
        cls.user = create_test_interactive_user(
            username="sessionArmHash", password=cls.password
        )

    def test_a_password_change_changes_the_hash(self):
        before = self.user.get_session_auth_hash()

        self.user.i_user.set_password(_password())
        self.user.i_user.save()

        self.assertNotEqual(before, self.user.get_session_auth_hash())

    def test_signing_out_everywhere_changes_the_hash(self):
        # Backdated first: creating the user already stamped a not-before this
        # same second, and a sign-out would rewrite the identical value.
        _set_not_before(self.user, _now() - 60)
        user = User.objects.get(username=self.user.username)
        before = user.get_session_auth_hash()

        sign_out_everywhere(user)

        self.assertNotEqual(before, user.get_session_auth_hash())

    def test_a_role_change_leaves_the_hash_alone(self):
        before = self.user.get_session_auth_hash()

        UserRole.objects.create(
            user=self.user.i_user, role=create_test_role(), audit_user_id=-1
        )

        self.assertEqual(before, self.user.get_session_auth_hash())

    def test_a_technical_user_hash_follows_its_password(self):
        # No i_user, so the password is the only component that can move here.
        technical = create_test_technical_user(
            username="sessionArmTech", password=_password(), staff=True
        )
        before = technical.get_session_auth_hash()

        technical.t_user.set_password(_password())
        technical.t_user.save()

        self.assertNotEqual(before, User.objects.get(
            username="sessionArmTech").get_session_auth_hash())


class SessionAuthHashCacheTest(TestCase):
    """The object cache is off under tests (USE_CACHE = not IS_TESTING); on
    here. A worker's cached copy of the user has to hash like the row, or a
    session opened on another worker after a password change is flushed here.
    """

    def setUp(self):
        self.user = create_test_interactive_user(
            username="sessionArmCache", password=_password()
        )
        cache.clear()
        User.USE_CACHE = True
        InteractiveUser.USE_CACHE = True
        self.addCleanup(self._restore)

    @staticmethod
    def _restore():
        User.USE_CACHE = False
        InteractiveUser.USE_CACHE = False
        cache.clear()

    def test_a_cached_copy_hashes_like_the_row(self):
        InteractiveUser.objects.all().filter(pk=self.user.i_user.pk).first(
        ).update_cache()
        User.objects.all().filter(pk=self.user.pk).first().update_cache()
        cached = User.objects.get(username=self.user.username)
        # Another worker changes the password: only the hash and salt move, so
        # the password is the one component that differs.
        detached = InteractiveUser.objects.all().get(pk=self.user.i_user.pk)
        detached.set_password(_password())
        InteractiveUser.objects.all().filter(pk=detached.pk).update(
            password=detached.password, private_key=detached.private_key
        )

        cache.clear()
        from_the_row = User.objects.get(username=self.user.username)

        self.assertEqual(
            cached.get_session_auth_hash(), from_the_row.get_session_auth_hash()
        )


class TokenAuthAdminSessionTest(openIMISGraphQLTestCase):
    """tokenAuth is what hands the frontend's staff users their admin session;
    every other session test calls open_admin_session directly."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.password = _password()
        cls.user = create_test_interactive_user(
            username="sessionArmTokenAuth", password=cls.password
        )

    def test_logging_in_opens_the_admin_session(self):
        response = self.query(
            'mutation { tokenAuth(username: "%s", password: "%s") { token } }'
            % (self.user.username, self.password)
        )

        self.assertResponseNoErrors(response)
        self.assertEqual(str(self.client.session[SESSION_KEY]), str(self.user.id))


class RevokedSessionTest(TestCase):
    """The request path, not the hash value: `get_user` reads
    `get_session_auth_fallback_hash` on a mismatch, and a value-level test
    cannot see that at all.
    """

    @classmethod
    def setUpTestData(cls):
        cls.password = _password()
        cls.user = create_test_interactive_user(
            username="sessionArmRevoked", password=cls.password
        )

    def test_a_session_authenticates_until_the_user_is_revoked(self):
        request = _request()
        self.assertTrue(open_admin_session(request, self.user))
        self.assertEqual(get_user(request).username, self.user.username)

        _set_not_before(self.user, _now() + 60)

        self.assertTrue(get_user(request).is_anonymous)

    # Rendering an admin page needs collected staticfiles under whitenoise's
    # manifest storage.
    @override_settings(
        STORAGES={
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {
                "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
            },
        }
    )
    def test_the_admin_site_refuses_a_revoked_session(self):
        self.client.force_login(self.user, backend=MODEL_BACKEND)
        admin_index = reverse("admin:index")
        self.assertEqual(self.client.get(admin_index).status_code, 200)

        _set_not_before(self.user, _now() + 60)

        response = self.client.get(admin_index)
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])


class SessionAuthFallbackHashTest(TestCase):
    """`SECRET_KEY_FALLBACKS` is empty in this deployment, so without these two
    the generator could be `return iter(())` and the suite would not notice.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = create_test_interactive_user(
            username="sessionArmFallback", password=_password()
        )

    def _session_request(self):
        request = _request()
        open_admin_session(request, self.user)
        return request

    def test_a_session_minted_under_a_rotated_key_is_still_accepted(self):
        request = self._session_request()
        retired_key = settings.SECRET_KEY

        with override_settings(
            SECRET_KEY="op3146-rotated", SECRET_KEY_FALLBACKS=[retired_key]
        ):
            self.assertEqual(get_user(request).username, self.user.username)
            # Re-stamped, so the next request verifies without the fallback.
            self.assertEqual(
                request.session[HASH_SESSION_KEY], self.user.get_session_auth_hash()
            )

    def test_the_same_session_is_refused_when_the_old_key_is_not_a_fallback(self):
        request = self._session_request()

        with override_settings(SECRET_KEY="op3146-rotated", SECRET_KEY_FALLBACKS=[]):
            self.assertTrue(get_user(request).is_anonymous)
