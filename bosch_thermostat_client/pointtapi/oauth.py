"""SingleKey ID login (OAuth with PKCE) and token refresh for POINTTAPI.

The login is the one the Bosch HomeCom Easy app uses. Its redirect goes to the
app's own `com.bosch.tt.dashtt.pointt://` scheme, which a browser cannot
follow, so the user copies the callback URL (or just the code) and the
consumer passes it to extract_code_from_callback_url.

Tokens are returned to the caller and never logged or written anywhere.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
import secrets
import time
import urllib.parse
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import unquote, urlencode

import aiohttp

from bosch_thermostat_client.exceptions import (
    DeviceConnectionError,
    DeviceException,
    FailedAuthException,
)

from .client import TIMEOUT

_LOGGER = logging.getLogger(__name__)

TOKEN_URL = "https://singlekey-id.com/auth/connect/token"
CLIENT_ID = "762162C0-FA2D-4540-AE66-6489F189FADC"
REDIRECT_URI = "com.bosch.tt.dashtt.pointt://app/login"
SCOPES = [
    "openid",
    "email",
    "profile",
    "offline_access",
    "pointt.gateway.claiming",
    "pointt.gateway.removal",
    "pointt.gateway.list",
    "pointt.gateway.users",
    "pointt.gateway.resource.dashapp",
    "pointt.castt.flow.token-exchange",
    "bacon",
]
# Refresh this long before the access token expires.
REFRESH_MARGIN_SECONDS = 300
# After a failed refresh, wait this long before the next attempt.
REFRESH_RETRY_SECONDS = 30


def generate_code_verifier() -> str:
    """Return a fresh PKCE code verifier (RFC 7636, 43 to 128 characters)."""
    return secrets.token_urlsafe(48)


def build_auth_url(code_verifier: str) -> tuple[str, str]:
    """Build the SingleKey ID login URL for the user to open in a browser.

    Returns (url, state). Pass code_verifier to exchange_code_for_tokens and
    state to extract_code_from_callback_url afterwards.
    """
    state = secrets.token_urlsafe(16)
    code_challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode("utf-8")).digest())
        .decode("utf-8")
        .rstrip("=")
    )
    query_params = {
        "redirect_uri": urllib.parse.quote_plus(REDIRECT_URI),
        "client_id": CLIENT_ID,
        "response_type": "code",
        "prompt": "login",
        "state": state,
        "nonce": secrets.token_urlsafe(16),
        "scope": urllib.parse.quote(" ".join(SCOPES)),
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "style_id": "tt_bsch",
        "suppressed_prompt": "login",
    }
    query = urllib.parse.quote(unquote(urlencode(query_params)))
    return_url_part = urllib.parse.quote_plus("/auth/connect/authorize/callback?")
    url = (
        f"https://singlekey-id.com/auth/en-us/login?ReturnUrl={return_url_part}{query}"
    )
    return url, state


def extract_code_from_callback_url(url: str | None, state: str) -> str | None:
    """Extract the authorization code from what the user pasted.

    Accepts the full callback URL (`com.bosch.tt.dashtt.pointt://app/login?code=...`),
    a bare query string copied from browser dev tools (`code=...&state=...`),
    or the code on its own. state is the value build_auth_url returned: when
    the pasted text carries a state that differs, FailedAuthException is
    raised. A bare code carries no state, so there is nothing to compare.
    """
    text = (url or "").strip()
    if not text:
        return None
    if "code=" in text:
        try:
            # urlparse().query is empty for a bare `code=...` string (no
            # scheme), so parse the whole string as a query then.
            query = urllib.parse.urlparse(text).query or text
            params = urllib.parse.parse_qs(query)
        except ValueError:
            _LOGGER.debug("Failed to parse callback URL")
            return None
        pasted_state = params.get("state")
        if pasted_state and pasted_state[0] != state:
            raise FailedAuthException(
                "The callback is from another login attempt. Start the login again."
            )
        codes = params.get("code")
        return codes[0] if codes else None
    # Without `code=`, a clean token is the code itself. Anything with URL or
    # query delimiters but no code is not.
    if not re.search(r"[\s?&/:]", text):
        return text
    return None


def _tokens(out: dict, refresh_token: str | None = None) -> dict[str, Any]:
    """Build the token dict; raise DeviceException on an unusable expires_in."""
    expires_in = out.get("expires_in", 3600)
    try:
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=float(expires_in))
    except (TypeError, ValueError, OverflowError):
        raise DeviceException(
            f"POINTTAPI token reply: expires_in is not a usable number: {expires_in!r}"
        ) from None
    return {
        "access_token": out["access_token"],
        "refresh_token": out.get("refresh_token") or refresh_token,
        "expires_at": expires_at.isoformat(),
    }


async def _post_token(session, data: dict, what: str) -> tuple[int, Any]:
    """POST to the token endpoint; return (status, parsed JSON or None)."""
    try:
        async with session.post(TOKEN_URL, data=data, timeout=TIMEOUT) as resp:
            if resp.status != 200:
                return resp.status, None
            return resp.status, await resp.json()
    except (aiohttp.ClientConnectionError, TimeoutError) as err:
        raise DeviceConnectionError(f"POINTTAPI {what}: {err}") from err
    except (aiohttp.ClientError, ValueError) as err:
        raise DeviceException(f"POINTTAPI {what}: {err}") from err


async def exchange_code_for_tokens(
    session, code: str, code_verifier: str
) -> dict[str, Any]:
    """Exchange an authorization code for tokens.

    Returns {"access_token", "refresh_token", "expires_at" (ISO 8601)}.
    Raises FailedAuthException when the code is refused, DeviceException
    when the reply cannot be read (expires_in not a number included).
    """
    data = {
        "grant_type": "authorization_code",
        "scope": " ".join(SCOPES),
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "client_id": CLIENT_ID,
        "code_verifier": code_verifier,
    }
    status, out = await _post_token(session, data, "token exchange")
    if status != 200:
        _LOGGER.warning("POINTTAPI token exchange failed: HTTP %s", status)
        raise FailedAuthException(
            "OAuth token exchange failed. Try the callback URL again."
        )
    if (
        not isinstance(out, dict)
        or "access_token" not in out
        or "refresh_token" not in out
    ):
        raise FailedAuthException(
            "OAuth response incomplete. Try the login step again."
        )
    return _tokens(out)


async def refresh_access_token(session, refresh_token: str) -> dict[str, Any]:
    """Get a new access token with the refresh token.

    Raises FailedAuthException when the refresh token is refused (HTTP 400 or
    401): the user has to log in again. Raises DeviceException on a server
    error or an unreadable reply (no access_token, or an unusable expires_in,
    included) and DeviceConnectionError on a network error: worth retrying.
    """
    data = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "scope": " ".join(SCOPES),
        "client_id": CLIENT_ID,
    }
    status, out = await _post_token(session, data, "token refresh")
    if status in (400, 401):
        _LOGGER.warning("POINTTAPI token refresh refused (HTTP %s)", status)
        raise FailedAuthException("Token expired or revoked. Please log in again.")
    if status != 200:
        raise DeviceException(f"POINTTAPI token refresh failed: HTTP {status}")
    if not isinstance(out, dict) or "access_token" not in out:
        raise DeviceException("POINTTAPI token refresh reply has no access_token")
    return _tokens(out, refresh_token)


def is_token_expired(
    expires_at: str | None, margin_seconds: int = REFRESH_MARGIN_SECONDS
) -> bool:
    """Return True if the token is expired or within margin_seconds of it."""
    if not expires_at:
        return True
    try:
        expiry = datetime.fromisoformat(expires_at)
        return datetime.now(timezone.utc) >= expiry - timedelta(seconds=margin_seconds)
    except (TypeError, ValueError):
        return True


class PoinTTAPIAuth:
    """Hold the tokens and refresh them before they expire.

    Pass async_get_access_token as PoinTTAPIClient's token_callback.
    on_refresh is called with the new token dict after every refresh, so the
    consumer can store it (Home Assistant: in the config entry).
    """

    def __init__(
        self,
        session,
        access_token: str | None,
        refresh_token: str | None,
        expires_at: str | None,
        on_refresh: Callable[[dict[str, Any]], None] | None = None,
    ):
        self._session = session
        self._access_token = access_token
        self._refresh_token = refresh_token
        self._expires_at = expires_at
        self._on_refresh = on_refresh
        self._lock = asyncio.Lock()
        self._retry_at = 0.0
        self._refresh_error: DeviceException | None = None

    def _valid(self) -> bool:
        """True when there is an access token outside the refresh margin."""
        return bool(self._access_token) and not is_token_expired(self._expires_at)

    async def async_get_access_token(self) -> str:
        """Return a valid access token, refreshing it when it is about to expire.

        Concurrent callers share one refresh. When a refresh fails for a
        passing reason (server or network error), the current token is used
        while it has not expired, and no new refresh is tried for
        REFRESH_RETRY_SECONDS: callers in that window get the current token or
        the same error. A missing access token counts as expired.
        """
        if not self._refresh_token:
            raise FailedAuthException("No refresh token. Please log in again.")
        if self._valid():
            return self._access_token
        async with self._lock:
            # Another caller may have refreshed, or failed to, while this one waited.
            if self._valid():
                return self._access_token
            # A waiter behind a refused refresh finds the token dropped.
            if not self._refresh_token:
                raise FailedAuthException("No refresh token. Please log in again.")
            if self._refresh_error and time.monotonic() < self._retry_at:
                return self._current_or_raise(self._refresh_error)
            try:
                tokens = await refresh_access_token(self._session, self._refresh_token)
            except FailedAuthException:
                # Refused: never send this token again.
                self._refresh_token = None
                raise
            except DeviceException as err:
                self._refresh_error = err
                self._retry_at = time.monotonic() + REFRESH_RETRY_SECONDS
                return self._current_or_raise(err)
            self._refresh_error = None
            self._access_token = tokens["access_token"]
            self._refresh_token = tokens["refresh_token"]
            self._expires_at = tokens["expires_at"]
        if self._on_refresh:
            self._on_refresh(tokens)
        return tokens["access_token"]

    def _current_or_raise(self, err: DeviceException) -> str:
        """Return the current token while it is still valid, else raise err."""
        if self._access_token and not is_token_expired(self._expires_at, 0):
            _LOGGER.info("POINTTAPI token refresh failed; current token still valid")
            return self._access_token
        # The same instance is raised to every caller in the window; drop the
        # frames each raise would add to it.
        raise err.with_traceback(None)
