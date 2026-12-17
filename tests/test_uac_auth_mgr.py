"""Tests for the User Access Credentials auth manager."""

import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import (
    ClientConnectionError,
    ClientPayloadError,
    ClientTimeout,
    ContentTypeError,
    ServerTimeoutError,
)

from yolink import uac_auth_mgr
from yolink.auth_mgr import YoLinkAuthMgr
from yolink.const import OAUTH2_TOKEN
from yolink.endpoint import Endpoints
from yolink.exception import YoLinkAuthFailError, YoLinkClientError
from yolink.local_auth_mgr import YoLinkLocalAuthMgr
from yolink.mqtt_client import YoLinkMqttClient
from yolink.uac_auth_mgr import (
    TOKEN_REQUEST_TIMEOUT_SEC,
    TOKEN_RETRY_DELAY_SEC,
    YoLinkUACAuthMgr,
)

START = 1_700_000_000.0
LIFETIME = 3600


class FakeClock:
    def __init__(self):
        self.now = START

    def time(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeRequest:
    def __init__(self, outcome, before):
        self._outcome = outcome
        self._before = before

    async def __aenter__(self):
        if self._before is not None:
            await self._before()
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        return self._outcome

    async def __aexit__(self, *exc_info):
        return False


def token_body(token="token", expires_in=LIFETIME):
    return {"access_token": token, "token_type": "Bearer", "expires_in": expires_in}


def response(status=200, body=None, json_error=None):
    resp = Mock(status=status)
    resp.json = AsyncMock(return_value=body, side_effect=json_error)
    return resp


def make_session(*outcomes, before=None):
    queue = list(outcomes)

    def post(**kwargs):
        if not queue:
            raise AssertionError("unexpected token request")
        return FakeRequest(queue.pop(0), before)

    session = Mock()
    session.post = Mock(side_effect=post)
    return session


class HeldResponse:
    def __init__(self):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    def reset(self):
        self.entered.clear()
        self.release.clear()

    async def __call__(self):
        self.entered.set()
        await self.release.wait()


class UACAuthMgrTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = FakeClock()
        fake_time = patch.object(uac_auth_mgr, "time", self.clock)
        fake_time.start()
        self.addCleanup(fake_time.stop)

    def manager(self, *outcomes, before=None):
        self.session = make_session(*outcomes, before=before)
        return YoLinkUACAuthMgr(self.session, "uaid", "secret")

    async def cached_manager(self, *outcomes, lifetime=LIFETIME):
        auth = self.manager(response(body=token_body("cached", lifetime)), *outcomes)
        await auth.check_and_refresh_token()
        return auth

    async def call_concurrently(self, auth, hold, callers=5):
        tasks = [
            asyncio.create_task(auth.check_and_refresh_token()) for _ in range(callers)
        ]
        await asyncio.wait_for(hold.entered.wait(), timeout=5)
        for _ in range(10):
            await asyncio.sleep(0)
        in_flight = self.session.post.call_count
        hold.release.set()
        tokens = await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)
        return in_flight, tokens

    async def refresh_failure(self, auth):
        with self.assertRaises(YoLinkClientError) as caught:
            await auth.check_and_refresh_token()
        self.assertIs(type(caught.exception), YoLinkClientError)
        return caught.exception


class UACTokenRequestTest(UACAuthMgrTestCase):
    def test_is_an_auth_manager_but_not_a_local_auth_manager(self):
        session = Mock()
        auth = YoLinkUACAuthMgr(session, "uaid", "secret")
        self.assertIsInstance(auth, YoLinkAuthMgr)
        self.assertNotIsInstance(auth, YoLinkLocalAuthMgr)
        self.assertFalse(issubclass(YoLinkUACAuthMgr, YoLinkLocalAuthMgr))
        self.assertIs(auth.client_session(), session)

    async def test_mqtt_client_gets_the_token_as_username_and_no_password(self):
        auth = self.manager(response(body=token_body("cloud-token")))
        mqtt = YoLinkMqttClient(auth, Endpoints.US.value, "localhost", 1883, {})
        self.assertEqual(await mqtt._check_and_refresh_token(), ("cloud-token", ""))

    def test_no_token_before_the_first_request(self):
        auth = self.manager()
        self.assertIsNone(auth.access_token())
        self.session.post.assert_not_called()

    async def test_first_call_requests_a_client_credentials_token(self):
        auth = self.manager(response(body=token_body("first")))
        self.assertEqual(await auth.check_and_refresh_token(), "first")
        self.session.post.assert_called_once_with(
            url=OAUTH2_TOKEN,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "grant_type": "client_credentials",
                "scope": "create",
                "client_id": "uaid",
                "client_secret": "secret",
            },
            timeout=ClientTimeout(total=TOKEN_REQUEST_TIMEOUT_SEC),
            raise_for_status=False,
        )
        self.assertEqual(auth.access_token(), "first")
        self.assertEqual(auth.http_auth_header(), "Bearer first")

    async def test_integer_and_fractional_lifetimes_are_accepted(self):
        for lifetime in (1, 0.5, 7200, 7200.5):
            with self.subTest(lifetime=lifetime):
                auth = self.manager(response(body=token_body("ok", lifetime)))
                self.assertEqual(await auth.check_and_refresh_token(), "ok")

    async def test_error_state_with_http_200_is_an_auth_failure(self):
        for msg in ("Auth Failed", "Not Support"):
            with self.subTest(msg=msg):
                auth = self.manager(response(body={"state": "error", "msg": msg}))
                with self.assertRaises(YoLinkAuthFailError) as caught:
                    await auth.check_and_refresh_token()
                self.assertEqual(caught.exception.code, "error")
                self.assertEqual(caught.exception.message, msg)
                self.assertIsNone(auth.access_token())

    async def test_error_state_without_a_usable_message_uses_a_placeholder(self):
        for body in (
            {"state": "error"},
            {"state": "error", "msg": ""},
            {"state": "error", "msg": None},
            {"state": "error", "msg": 42},
            {"state": "error", "msg": ["Auth Failed"]},
        ):
            with self.subTest(body=body):
                auth = self.manager(response(body=body))
                with self.assertRaises(YoLinkAuthFailError) as caught:
                    await auth.check_and_refresh_token()
                self.assertEqual(caught.exception.message, "unknown error")

    async def test_error_state_wins_over_token_fields(self):
        body = {**token_body("ignored"), "state": "error", "msg": "Auth Failed"}
        auth = self.manager(response(body=body))
        with self.assertRaises(YoLinkAuthFailError):
            await auth.check_and_refresh_token()
        self.assertIsNone(auth.access_token())

    async def test_http_401_and_403_are_auth_failures(self):
        body = {"error": "invalid_client", "error_description": "Bad credentials"}
        for status in (401, 403):
            with self.subTest(status=status):
                auth = self.manager(response(status, body))
                with self.assertRaises(YoLinkAuthFailError) as caught:
                    await auth.check_and_refresh_token()
                self.assertEqual(caught.exception.code, "invalid_client")
                self.assertEqual(caught.exception.message, "Bad credentials")
                self.assertIsNone(auth.access_token())

    async def test_other_http_error_statuses_are_client_errors(self):
        body = {"error": "server_error", "error_description": "Try again later"}
        for status in (400, 404, 429, 500, 502, 503):
            with self.subTest(status=status):
                auth = self.manager(response(status, body))
                error = await self.refresh_failure(auth)
                self.assertEqual(error.code, "server_error")
                self.assertEqual(error.message, "Try again later")
                self.assertIsNone(auth.access_token())

    async def test_http_error_without_a_usable_body_reports_the_status(self):
        unusable = (
            {"body": None},
            {"body": []},
            {"body": {}},
            {"body": {"error": 5, "error_description": ""}},
            {"body": {"error": "", "error_description": None}},
            {"json_error": ValueError("not json")},
            {"json_error": ContentTypeError(Mock(), ())},
            {"json_error": ClientPayloadError("truncated")},
            {"json_error": OSError("reset")},
            {"json_error": asyncio.TimeoutError()},
        )
        for status, expected in (
            (401, YoLinkAuthFailError),
            (403, YoLinkAuthFailError),
            (400, YoLinkClientError),
            (500, YoLinkClientError),
            (503, YoLinkClientError),
        ):
            for kwargs in unusable:
                with self.subTest(status=status, **kwargs):
                    auth = self.manager(response(status, **kwargs))
                    with self.assertRaises(expected) as caught:
                        await auth.check_and_refresh_token()
                    self.assertIs(type(caught.exception), expected)
                    self.assertEqual(caught.exception.code, "unknown")
                    self.assertEqual(caught.exception.message, f"HTTP {status}")

    async def test_success_body_that_is_not_json_is_an_invalid_response(self):
        for error in (
            ValueError("not json"),
            ContentTypeError(Mock(), ()),
            ClientPayloadError("truncated"),
        ):
            with self.subTest(error=type(error).__name__):
                auth = self.manager(response(json_error=error))
                failure = await self.refresh_failure(auth)
                self.assertEqual(failure.code, "invalid_response")
                self.assertIs(failure.__cause__, error)
                self.assertIsNone(auth.access_token())

    async def test_success_body_that_is_not_an_object_is_an_invalid_response(self):
        for body in (None, [], [token_body()], "token", 7, True):
            with self.subTest(body=body):
                auth = self.manager(response(body=body))
                failure = await self.refresh_failure(auth)
                self.assertEqual(failure.code, "invalid_response")
                self.assertIsNone(auth.access_token())

    async def test_missing_or_unusable_access_token_is_an_invalid_response(self):
        for access_token in (None, "", 0, 5, ["token"], {"token": "x"}):
            with self.subTest(access_token=access_token):
                auth = self.manager(
                    response(body={"access_token": access_token, "expires_in": 60})
                )
                failure = await self.refresh_failure(auth)
                self.assertEqual(failure.code, "invalid_response")
                self.assertIn("access token", failure.message)
                self.assertIsNone(auth.access_token())
        auth = self.manager(response(body={"expires_in": 60}))
        failure = await self.refresh_failure(auth)
        self.assertEqual(failure.code, "invalid_response")

    async def test_invalid_lifetime_is_an_invalid_response(self):
        missing = object()
        for lifetime in (
            missing,
            None,
            "3600",
            "abc",
            True,
            False,
            0,
            0.0,
            -1,
            -0.5,
            float("nan"),
            float("inf"),
            float("-inf"),
            10**400,
            [3600],
            {"seconds": 3600},
        ):
            with self.subTest(lifetime=lifetime):
                body = {"access_token": "token"}
                if lifetime is not missing:
                    body["expires_in"] = lifetime
                auth = self.manager(response(body=body))
                failure = await self.refresh_failure(auth)
                self.assertEqual(failure.code, "invalid_response")
                self.assertIn("lifetime", failure.message)
                self.assertIsNone(auth.access_token())

    async def test_timeout_and_transport_errors_are_client_errors(self):
        for error, reason in (
            (asyncio.TimeoutError(), "TimeoutError"),
            (ServerTimeoutError("read timed out"), "read timed out"),
            (ClientConnectionError("connection lost"), "connection lost"),
            (ConnectionResetError("reset by peer"), "reset by peer"),
        ):
            with self.subTest(error=type(error).__name__):
                auth = self.manager(error)
                failure = await self.refresh_failure(auth)
                self.assertEqual(failure.code, "request_failed")
                self.assertEqual(failure.message, reason)
                self.assertIs(failure.__cause__, error)
                self.assertIsNone(auth.access_token())

    async def test_timeout_while_reading_the_success_body_is_a_client_error(self):
        error = asyncio.TimeoutError()
        auth = self.manager(response(json_error=error))
        failure = await self.refresh_failure(auth)
        self.assertEqual(failure.code, "request_failed")
        self.assertIs(failure.__cause__, error)

    async def test_failed_first_request_is_not_cached(self):
        auth = self.manager(response(status=503), response(body=token_body("second")))
        await self.refresh_failure(auth)
        self.assertEqual(await auth.check_and_refresh_token(), "second")
        self.assertEqual(self.session.post.call_count, 2)


class UACTokenRefreshTest(UACAuthMgrTestCase):
    async def test_fresh_token_is_reused_without_a_request(self):
        auth = self.manager(response(body=token_body("first")))
        await auth.check_and_refresh_token()
        for elapsed in (0, 1, LIFETIME / 2 - 2):
            self.clock.advance(elapsed)
            self.assertEqual(await auth.check_and_refresh_token(), "first")
        self.assertEqual(auth.access_token(), "first")
        self.assertEqual(self.session.post.call_count, 1)

    async def test_token_is_refreshed_at_half_of_its_lifetime(self):
        auth = self.manager(
            response(body=token_body("first")), response(body=token_body("second"))
        )
        await auth.check_and_refresh_token()
        self.clock.advance(LIFETIME / 2 - 1)
        self.assertEqual(await auth.check_and_refresh_token(), "first")
        self.assertEqual(self.session.post.call_count, 1)
        self.clock.advance(1)
        self.assertEqual(await auth.check_and_refresh_token(), "second")
        self.assertEqual(self.session.post.call_count, 2)
        self.assertEqual(auth.access_token(), "second")

    async def test_refresh_point_follows_the_lifetime_of_each_response(self):
        auth = self.manager(
            response(body=token_body("first", 100)),
            response(body=token_body("second", 7200)),
            response(body=token_body("third")),
        )
        await auth.check_and_refresh_token()
        self.clock.advance(49)
        self.assertEqual(await auth.check_and_refresh_token(), "first")
        self.clock.advance(1)
        self.assertEqual(await auth.check_and_refresh_token(), "second")
        self.clock.advance(3599)
        self.assertEqual(await auth.check_and_refresh_token(), "second")
        self.clock.advance(1)
        self.assertEqual(await auth.check_and_refresh_token(), "third")
        self.assertEqual(self.session.post.call_count, 3)

    async def test_lifetime_is_counted_from_before_the_request(self):
        async def slow_response():
            self.clock.advance(10)

        auth = self.manager(
            response(body=token_body("first")),
            response(body=token_body("second")),
            before=slow_response,
        )
        await auth.check_and_refresh_token()
        self.clock.advance(LIFETIME / 2 - 11)
        self.assertEqual(await auth.check_and_refresh_token(), "first")
        self.clock.advance(1)
        self.assertEqual(await auth.check_and_refresh_token(), "second")
        self.assertEqual(self.session.post.call_count, 2)

    async def test_refresh_request_uses_the_same_credentials(self):
        auth = self.manager(
            response(body=token_body("first")), response(body=token_body("second"))
        )
        await auth.check_and_refresh_token()
        self.clock.advance(LIFETIME / 2)
        await auth.check_and_refresh_token()
        first, second = self.session.post.call_args_list
        self.assertEqual(first, second)

    async def test_failed_refresh_keeps_the_cached_token(self):
        failures = {
            "http 503": response(status=503),
            "http 400": response(status=400, body={"error": "invalid_request"}),
            "not an object": response(body=["not", "an", "object"]),
            "invalid lifetime": response(body=token_body("new", 0)),
            "not json": response(json_error=ValueError("not json")),
            "timeout": asyncio.TimeoutError(),
            "connection": ClientConnectionError("connection lost"),
        }
        for label, failure in failures.items():
            with self.subTest(failure=label):
                auth = await self.cached_manager(failure)
                self.clock.advance(LIFETIME / 2)
                self.assertEqual(await auth.check_and_refresh_token(), "cached")
                self.assertEqual(auth.access_token(), "cached")
                self.assertEqual(self.session.post.call_count, 2)

    async def test_failed_refresh_is_retried_after_the_retry_delay(self):
        auth = await self.cached_manager(
            response(status=503), response(body=token_body("renewed"))
        )
        self.clock.advance(LIFETIME / 2)
        self.assertEqual(await auth.check_and_refresh_token(), "cached")
        self.clock.advance(TOKEN_RETRY_DELAY_SEC - 1)
        self.assertEqual(await auth.check_and_refresh_token(), "cached")
        self.assertEqual(self.session.post.call_count, 2)
        self.clock.advance(1)
        self.assertEqual(await auth.check_and_refresh_token(), "renewed")
        self.assertEqual(self.session.post.call_count, 3)
        self.assertEqual(auth.access_token(), "renewed")

    async def test_retry_delay_does_not_extend_past_the_expiry(self):
        auth = await self.cached_manager(
            response(status=503), response(status=503), lifetime=100
        )
        self.clock.advance(80)
        self.assertEqual(await auth.check_and_refresh_token(), "cached")
        self.clock.advance(19)
        self.assertEqual(await auth.check_and_refresh_token(), "cached")
        self.assertEqual(self.session.post.call_count, 2)
        self.clock.advance(1)
        error = await self.refresh_failure(auth)
        self.assertEqual(error.message, "HTTP 503")
        self.assertEqual(self.session.post.call_count, 3)

    async def test_failed_refresh_just_before_expiry_keeps_the_cached_token(self):
        auth = await self.cached_manager(response(status=503))
        self.clock.advance(LIFETIME - 1)
        self.assertEqual(await auth.check_and_refresh_token(), "cached")

    async def test_failed_refresh_at_or_after_expiry_raises(self):
        for elapsed in (LIFETIME, LIFETIME + 1, LIFETIME * 10):
            with self.subTest(elapsed=elapsed):
                auth = await self.cached_manager(
                    response(status=503, body={"error": "server_error"})
                )
                self.clock.advance(elapsed)
                error = await self.refresh_failure(auth)
                self.assertEqual(error.code, "server_error")
                self.assertEqual(error.message, "HTTP 503")

    async def test_auth_failure_is_not_masked_by_the_cached_token(self):
        refused = (
            response(body={"state": "error", "msg": "Auth Failed"}),
            response(status=401, body={"error": "invalid_client"}),
            response(status=403),
        )
        for outcome in refused:
            for elapsed in (LIFETIME / 2, LIFETIME - 1, LIFETIME):
                with self.subTest(outcome=outcome, elapsed=elapsed):
                    auth = await self.cached_manager(outcome)
                    self.clock.advance(elapsed)
                    with self.assertRaises(YoLinkAuthFailError):
                        await auth.check_and_refresh_token()
                    self.assertEqual(self.session.post.call_count, 2)

    async def test_refresh_succeeds_again_after_an_auth_failure(self):
        auth = await self.cached_manager(
            response(body={"state": "error", "msg": "Auth Failed"}),
            response(body=token_body("renewed")),
        )
        self.clock.advance(LIFETIME / 2)
        with self.assertRaises(YoLinkAuthFailError):
            await auth.check_and_refresh_token()
        self.assertEqual(await auth.check_and_refresh_token(), "renewed")
        self.assertEqual(auth.access_token(), "renewed")

    async def test_concurrent_callers_share_one_token_request(self):
        hold = HeldResponse()
        auth = self.manager(response(body=token_body("shared")), before=hold)
        in_flight, tokens = await self.call_concurrently(auth, hold)
        self.assertEqual(in_flight, 1)
        self.assertEqual(tokens, ["shared"] * 5)
        self.assertEqual(self.session.post.call_count, 1)

    async def test_concurrent_callers_share_one_refresh_request(self):
        hold = HeldResponse()
        auth = self.manager(
            response(body=token_body("first")),
            response(body=token_body("renewed")),
            before=hold,
        )
        hold.release.set()
        await auth.check_and_refresh_token()
        hold.reset()
        self.clock.advance(LIFETIME / 2)
        in_flight, tokens = await self.call_concurrently(auth, hold)
        self.assertEqual(in_flight, 2)
        self.assertEqual(tokens, ["renewed"] * 5)
        self.assertEqual(self.session.post.call_count, 2)
