"""Regression tests for the production-only security gate on ``MODE``.

The assembly normalises ``MODE`` to lower case -- ``settings.MODE`` is always
``'prod'`` or ``'dev'`` (``openIMIS/settings/common.py``:
``MODE = os.environ.get("MODE", 'prod').lower()``). Several production-only
gates in core historically compared it against the upper-case literal
``"PROD"``, which never matched, silently disabling the prod-only security
middleware: no rate limiting and no security headers.

These tests pin the gate to a case-insensitive comparison. They are DB-free
(``SimpleTestCase`` + ``RequestFactory``) and drive ``MODE`` through
``override_settings`` so the real code path -- including the shared
``core.utils.is_production_mode`` helper, which reads ``django.conf.settings``
-- is exercised.
"""

from unittest.mock import patch

from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings
from rest_framework.exceptions import Throttled

from core.middleware import GraphQLRateLimitMiddleware, SecurityHeadersMiddleware
from core.jwt_authentication import JWTAuthentication


# The headers SecurityHeadersMiddleware adds only in production.
PROD_ONLY_SECURITY_HEADERS = (
    "Content-Security-Policy",
    "Referrer-Policy",
    "Permissions-Policy",
    "Strict-Transport-Security",
    "X-Frame-Options",
    "X-Content-Type-Options",
)


class SecurityHeadersMiddlewareModeTest(SimpleTestCase):
    """SecurityHeadersMiddleware must add its headers whenever MODE is prod,
    whatever the case MODE is written in."""

    def _response_for_mode(self, mode):
        def get_response(_request):
            return HttpResponse("ok")

        middleware = SecurityHeadersMiddleware(get_response)
        request = RequestFactory().get("/")
        with override_settings(MODE=mode):
            return middleware(request)

    def test_security_headers_present_in_prod_regardless_of_case(self):
        # "PROD" is the only value the unpatched gate matches; "prod" (the value
        # the assembly actually produces) and "Prod" prove case-insensitivity.
        for mode in ("prod", "PROD", "Prod"):
            with self.subTest(mode=mode):
                response = self._response_for_mode(mode)
                for header in PROD_ONLY_SECURITY_HEADERS:
                    self.assertIn(
                        header,
                        response,
                        msg=f"{header} missing when MODE={mode!r}",
                    )

    def test_security_headers_absent_in_dev(self):
        response = self._response_for_mode("dev")
        for header in PROD_ONLY_SECURITY_HEADERS:
            self.assertNotIn(
                header,
                response,
                msg=f"{header} must not be set in dev mode",
            )


class GraphQLRateLimitMiddlewareModeTest(SimpleTestCase):
    """GraphQLRateLimitMiddleware must evaluate the rate limit on the GraphQL
    endpoint in prod, whatever the case MODE is written in, and never in dev."""

    def _run(self, mode, path="/api/graphql", limited=True):
        def get_response(_request):
            return HttpResponse("ok")

        middleware = GraphQLRateLimitMiddleware(get_response)
        request = RequestFactory().get(path)
        with override_settings(MODE=mode), patch(
            "core.middleware.is_ratelimited", return_value=limited
        ) as mocked_is_ratelimited:
            response = middleware(request)
        return response, mocked_is_ratelimited

    def test_graphql_requests_are_throttled_in_prod_regardless_of_case(self):
        for mode in ("prod", "PROD"):
            with self.subTest(mode=mode):
                response, mocked_is_ratelimited = self._run(mode, limited=True)
                self.assertTrue(mocked_is_ratelimited.called)
                self.assertEqual(response.status_code, 429)

    def test_graphql_requests_not_throttled_in_dev(self):
        response, mocked_is_ratelimited = self._run("dev", limited=True)
        self.assertFalse(mocked_is_ratelimited.called)
        self.assertEqual(response.status_code, 200)

    def test_non_graphql_path_passes_through_in_prod(self):
        response, mocked_is_ratelimited = self._run(
            "prod", path="/api/other", limited=True
        )
        self.assertFalse(mocked_is_ratelimited.called)
        self.assertEqual(response.status_code, 200)


class JWTAuthenticationRateLimitModeTest(SimpleTestCase):
    """JWTAuthentication.check_rate_limit must reach the rate-limit check in
    prod, whatever the case MODE is written in, and skip it in dev."""

    def _check(self, mode, limited=False):
        request = RequestFactory().get("/api/api_fhir_r4/")
        with override_settings(MODE=mode), patch(
            "core.jwt_authentication.is_ratelimited", return_value=limited
        ) as mocked_is_ratelimited:
            JWTAuthentication.check_rate_limit(request)
        return mocked_is_ratelimited

    def test_rate_limit_evaluated_in_prod_regardless_of_case(self):
        for mode in ("prod", "PROD"):
            with self.subTest(mode=mode):
                mocked_is_ratelimited = self._check(mode, limited=False)
                self.assertTrue(mocked_is_ratelimited.called)

    def test_rate_limit_skipped_in_dev(self):
        mocked_is_ratelimited = self._check("dev", limited=False)
        self.assertFalse(mocked_is_ratelimited.called)

    def test_throttled_raised_when_limited_in_prod(self):
        with self.assertRaises(Throttled):
            self._check("prod", limited=True)
