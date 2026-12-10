"""Tests for the POINTTAPI login and token refresh (ported from ha_bosch)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import urllib.parse
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from bosch_thermostat_client.exceptions import (
    DeviceConnectionError,
    DeviceException,
    FailedAuthException,
)
from bosch_thermostat_client.pointtapi import (
    PoinTTAPIAuth,
    build_auth_url,
    exchange_code_for_tokens,
    extract_code_from_callback_url,
    generate_code_verifier,
    is_token_expired,
    oauth,
    refresh_access_token,
)
from bosch_thermostat_client.pointtapi.client import TIMEOUT
from bosch_thermostat_client.pointtapi.oauth import CLIENT_ID


def _ctx(resp):
    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=resp)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


def _session(status, body=None):
    resp = AsyncMock()
    resp.status = status
    resp.json = AsyncMock(return_value=body or {})
    session = MagicMock()
    session.post = MagicMock(return_value=_ctx(resp))
    return session


def _iso(**delta):
    return (datetime.now(timezone.utc) + timedelta(**delta)).isoformat()


class TestExtractCode:
    @pytest.mark.parametrize(
        "pasted, code",
        [
            ("com.bosch.tt.dashtt.pointt://app/login?code=ABC123&state=xyz", "ABC123"),
            (
                "com.bosch.tt.dashtt.pointt://app/login?code=A%20B%20C&state=xyz",
                "A B C",
            ),
            ("  com.bosch.tt.dashtt.pointt://app/login?code=XYZ  ", "XYZ"),
            ("code=ABC-1&state=xyz", "ABC-1"),
            ("3E7A9F2B1C4D5E6F-1", "3E7A9F2B1C4D5E6F-1"),
            ("  XYZ-1  ", "XYZ-1"),
            ("com.bosch.tt.dashtt.pointt://app/login?state=xyz", None),
            ("com.bosch.tt.dashtt.pointt://app/login", None),
            ("", None),
            (None, None),
        ],
    )
    def test_extract(self, pasted, code):
        assert extract_code_from_callback_url(pasted, "xyz") == code

    @pytest.mark.parametrize(
        "pasted",
        [
            "com.bosch.tt.dashtt.pointt://app/login?code=ABC&state=other",
            "code=ABC&state=other",
        ],
    )
    def test_state_from_another_login_raises(self, pasted):
        with pytest.raises(FailedAuthException):
            extract_code_from_callback_url(pasted, "xyz")

    def test_state_from_build_auth_url_matches(self):
        _, state = build_auth_url(generate_code_verifier())
        pasted = f"com.bosch.tt.dashtt.pointt://app/login?code=ABC&state={state}"
        assert extract_code_from_callback_url(pasted, state) == "ABC"


class TestIsTokenExpired:
    @pytest.mark.parametrize("value", [None, "", "not-a-date"])
    def test_missing_or_bad_is_expired(self, value):
        assert is_token_expired(value) is True

    def test_future_past_and_margin(self):
        assert is_token_expired(_iso(hours=1)) is False
        assert is_token_expired(_iso(hours=-1)) is True
        assert is_token_expired(_iso(minutes=4)) is True  # inside the 5 min margin
        assert is_token_expired(_iso(seconds=30), margin_seconds=10) is False


class TestBuildAuthUrl:
    def test_url_shape(self):
        url, state = build_auth_url("v" * 43)
        assert url.startswith("https://singlekey-id.com/auth/en-us/login?ReturnUrl=")
        assert CLIENT_ID in url
        assert "redirect_uri" in url
        assert state in urllib.parse.unquote(url)

    def test_verifier_is_required(self):
        with pytest.raises(TypeError):
            build_auth_url()  # type: ignore[call-arg]

    def test_state_and_nonce_are_fresh_per_login(self):
        (url1, state1), (url2, state2) = (
            build_auth_url("v" * 43),
            build_auth_url("v" * 43),
        )
        assert state1 != state2
        nonce = [p for p in urllib.parse.unquote(url1).split("&") if "nonce" in p]
        assert nonce and nonce[0] not in urllib.parse.unquote(url2)

    def test_challenge_follows_the_verifier(self):
        verifier = generate_code_verifier()
        assert 43 <= len(verifier) <= 128
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )
        assert challenge in urllib.parse.unquote(build_auth_url(verifier)[0])


class TestExchangeCode:
    @pytest.mark.asyncio
    async def test_success(self):
        session = _session(
            200, {"access_token": "at", "refresh_token": "rt", "expires_in": 3600}
        )
        tokens = await exchange_code_for_tokens(session, "code", code_verifier="v" * 43)
        assert tokens["access_token"] == "at"
        assert tokens["refresh_token"] == "rt"
        assert is_token_expired(tokens["expires_at"]) is False
        assert session.post.call_args.kwargs["data"]["code_verifier"] == "v" * 43
        assert session.post.call_args.kwargs["timeout"] is TIMEOUT

    @pytest.mark.asyncio
    async def test_verifier_is_required(self):
        with pytest.raises(TypeError):
            await exchange_code_for_tokens(_session(200), "code")  # type: ignore[call-arg]

    @pytest.mark.asyncio
    async def test_refused_code_raises_failed_auth(self):
        with pytest.raises(FailedAuthException):
            await exchange_code_for_tokens(_session(400), "bad", "v" * 43)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("body", [{"id_token": "x"}, {"access_token": "at"}])
    async def test_incomplete_response_raises_failed_auth(self, body):
        with pytest.raises(FailedAuthException):
            await exchange_code_for_tokens(_session(200, body), "code", "v" * 43)


class TestRefresh:
    @pytest.mark.asyncio
    async def test_success_without_code_verifier(self):
        session = _session(
            200,
            {"access_token": "new_at", "refresh_token": "new_rt", "expires_in": 7200},
        )
        tokens = await refresh_access_token(session, "old_rt")
        assert (tokens["access_token"], tokens["refresh_token"]) == ("new_at", "new_rt")
        assert "code_verifier" not in session.post.call_args.kwargs["data"]

    @pytest.mark.asyncio
    async def test_keeps_old_refresh_token_when_none_comes_back(self):
        tokens = await refresh_access_token(
            _session(200, {"access_token": "at"}), "kept"
        )
        assert tokens["refresh_token"] == "kept"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [400, 401])
    async def test_refused_raises_failed_auth(self, status):
        with pytest.raises(FailedAuthException):
            await refresh_access_token(_session(status), "rt")

    @pytest.mark.asyncio
    async def test_5xx_raises_device_exception(self):
        with pytest.raises(DeviceException):
            await refresh_access_token(_session(503), "rt")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error", [TimeoutError("timed out"), aiohttp.ClientConnectionError("down")]
    )
    async def test_network_error_raises_connection_error(self, error):
        session = MagicMock()
        session.post = MagicMock(side_effect=error)
        with pytest.raises(DeviceConnectionError):
            await refresh_access_token(session, "rt")

    @pytest.mark.asyncio
    async def test_missing_access_token_raises_device_exception(self):
        with pytest.raises(DeviceException, match="access_token"):
            await refresh_access_token(_session(200, {"expires_in": 3600}), "rt")

    @pytest.mark.asyncio
    async def test_unreadable_body_raises_device_exception(self):
        session = _session(200)
        session.post.return_value.__aenter__.return_value.json = AsyncMock(
            side_effect=ValueError("not json")
        )
        with pytest.raises(DeviceException):
            await refresh_access_token(session, "rt")

    @pytest.mark.asyncio
    async def test_token_post_has_the_client_timeout(self):
        session = _session(200, {"access_token": "at"})
        await refresh_access_token(session, "rt")
        assert session.post.call_args.kwargs["timeout"] is TIMEOUT

    @pytest.mark.asyncio
    @pytest.mark.parametrize("expires_in", [600, 7200, "600"])
    async def test_expiry_follows_expires_in(self, expires_in):
        tokens = await refresh_access_token(
            _session(200, {"access_token": "at", "expires_in": expires_in}), "rt"
        )
        left = (
            datetime.fromisoformat(tokens["expires_at"]) - datetime.now(timezone.utc)
        ).total_seconds()
        assert abs(left - float(expires_in)) < 5

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "expires_in", [None, "soon", [3600], float("nan"), float("inf"), 1e15]
    )
    async def test_non_numeric_expires_in_raises_device_exception(self, expires_in):
        with pytest.raises(DeviceException, match="expires_in"):
            await refresh_access_token(
                _session(200, {"access_token": "at", "expires_in": expires_in}), "rt"
            )


class TestPoinTTAPIAuth:
    def _auth(self, session, expires_at, access_token="old_at", refresh_token="old_rt"):
        on_refresh = MagicMock()
        auth = PoinTTAPIAuth(
            session, access_token, refresh_token, expires_at, on_refresh
        )
        return auth, on_refresh

    @pytest.mark.asyncio
    async def test_valid_token_is_returned_without_refresh(self):
        session = MagicMock()
        auth, on_refresh = self._auth(session, _iso(hours=1))
        assert await auth.async_get_access_token() == "old_at"
        session.post.assert_not_called()
        on_refresh.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_refresh_token_raises_failed_auth(self):
        auth, _ = self._auth(MagicMock(), _iso(hours=1), refresh_token="")
        with pytest.raises(FailedAuthException):
            await auth.async_get_access_token()

    @pytest.mark.asyncio
    async def test_expired_token_is_refreshed_and_reported(self):
        session = _session(
            200,
            {"access_token": "new_at", "refresh_token": "new_rt", "expires_in": 3600},
        )
        auth, on_refresh = self._auth(session, _iso(hours=-1))
        assert await auth.async_get_access_token() == "new_at"
        tokens = on_refresh.call_args.args[0]
        assert (tokens["access_token"], tokens["refresh_token"]) == ("new_at", "new_rt")
        # The new token is kept: no second refresh.
        assert await auth.async_get_access_token() == "new_at"
        assert session.post.call_count == 1

    @pytest.mark.asyncio
    async def test_passing_failure_keeps_a_still_valid_token(self):
        # Inside the refresh margin, so a refresh is tried, but not expired yet.
        auth, on_refresh = self._auth(_session(503), _iso(seconds=120))
        assert await auth.async_get_access_token() == "old_at"
        on_refresh.assert_not_called()

    @pytest.mark.asyncio
    async def test_passing_failure_with_expired_token_raises(self):
        auth, _ = self._auth(_session(503), _iso(seconds=-10))
        with pytest.raises(DeviceException):
            await auth.async_get_access_token()

    @pytest.mark.asyncio
    async def test_passing_failure_without_access_token_raises(self):
        auth, _ = self._auth(_session(503), _iso(seconds=120), access_token="")
        with pytest.raises(DeviceException):
            await auth.async_get_access_token()

    @pytest.mark.asyncio
    async def test_refused_refresh_raises_failed_auth(self):
        auth, on_refresh = self._auth(_session(401), _iso(seconds=-10))
        with pytest.raises(FailedAuthException):
            await auth.async_get_access_token()
        on_refresh.assert_not_called()

    @pytest.mark.asyncio
    async def test_missing_access_token_counts_as_expired(self):
        session = _session(200, {"access_token": "new_at", "expires_in": 3600})
        auth, _ = self._auth(session, _iso(hours=1), access_token=None)
        assert await auth.async_get_access_token() == "new_at"
        assert session.post.call_count == 1

    @pytest.mark.asyncio
    async def test_next_refresh_sends_the_rotated_token(self):
        session = _session(
            200, {"access_token": "at2", "refresh_token": "rt2", "expires_in": 3600}
        )
        auth, _ = self._auth(session, _iso(hours=-1), refresh_token="rt1")
        await auth.async_get_access_token()
        auth._expires_at = _iso(hours=-1)
        await auth.async_get_access_token()
        sent = [c.kwargs["data"]["refresh_token"] for c in session.post.call_args_list]
        assert sent == ["rt1", "rt2"]


def _slow_session(status, body=None):
    """A session whose token POST yields to the loop, so callers overlap."""
    calls = []

    class Resp:
        def __init__(self):
            self.status = status

        async def json(self):
            return body or {}

    class Ctx:
        async def __aenter__(self):
            calls.append(1)
            await asyncio.sleep(0.01)
            return Resp()

        async def __aexit__(self, *exc):
            return False

    session = MagicMock()
    session.post = MagicMock(side_effect=lambda *a, **k: Ctx())
    return session, calls


class TestConcurrentRefresh:
    @staticmethod
    def _auth(session, expires_at, access_token="old_at"):
        return PoinTTAPIAuth(session, access_token, "rt", expires_at)

    @pytest.mark.asyncio
    async def test_concurrent_callers_near_expiry_send_one_refresh(self):
        session, calls = _slow_session(
            200, {"access_token": "new_at", "refresh_token": "rt2", "expires_in": 3600}
        )
        auth = self._auth(session, _iso(seconds=120))
        tokens = await asyncio.gather(
            *(auth.async_get_access_token() for _ in range(10))
        )
        assert tokens == ["new_at"] * 10
        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_concurrent_callers_against_a_failing_endpoint_send_one_refresh(
        self,
    ):
        session, calls = _slow_session(503)
        auth = self._auth(session, _iso(seconds=120))
        tokens = await asyncio.gather(
            *(auth.async_get_access_token() for _ in range(10))
        )
        assert tokens == ["old_at"] * 10
        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_back_off_raises_the_same_error_once_the_token_expired(self):
        session, calls = _slow_session(503)
        auth = self._auth(session, _iso(seconds=-10))
        results = await asyncio.gather(
            *(auth.async_get_access_token() for _ in range(5)), return_exceptions=True
        )
        assert all(isinstance(r, DeviceException) for r in results)
        assert len({id(r) for r in results}) == 1
        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_call_after_the_back_off_tries_again(self, monkeypatch):
        session, calls = _slow_session(503)
        auth = self._auth(session, _iso(seconds=120))
        clock = [1000.0]
        # Replace oauth's own `time`, not time.monotonic: asyncio runs on that.
        monkeypatch.setattr(oauth, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        await auth.async_get_access_token()
        await auth.async_get_access_token()
        assert len(calls) == 1
        clock[0] += oauth.REFRESH_RETRY_SECONDS + 1
        await auth.async_get_access_token()
        assert len(calls) == 2

    @pytest.mark.asyncio
    async def test_concurrent_callers_against_a_refusal_send_one_refresh(self):
        session, calls = _slow_session(400)
        auth = self._auth(session, _iso(seconds=-10))
        results = await asyncio.gather(
            *(auth.async_get_access_token() for _ in range(10)), return_exceptions=True
        )
        assert all(isinstance(r, FailedAuthException) for r in results)
        assert len(calls) == 1
        with pytest.raises(FailedAuthException):
            await auth.async_get_access_token()
        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_shared_error_traceback_does_not_grow(self):
        session, _ = _slow_session(503)
        auth = self._auth(session, _iso(seconds=-10))
        errors = []
        for _ in range(20):
            try:
                await auth.async_get_access_token()
            except DeviceException as err:
                errors.append(err)
        assert len({id(e) for e in errors}) == 1
        depth, tb = 0, errors[-1].__traceback__
        while tb:
            depth, tb = depth + 1, tb.tb_next
        assert depth < 10
