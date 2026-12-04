"""
Betfair session self-healing (automatic re-login).

Why: on 2026-06-01 the daemon's Betfair session token died after ~10 days
of uptime. keep_alive started failing, every Betfair call after that was
rejected, and tips were parsed but never placed until a manual restart.
The 04:00 UTC restart timer was added as a stop-gap. This module is the
proper fix: the client heals itself the moment the session dies.

install_auto_relogin(client) patches one live APIClient instance:

  1. Betting calls (list_market_catalogue, list_market_book, place_orders,
     list_current_orders, list_cleared_orders, ...). If Betfair rejects a
     call because the session is invalid (INVALID_SESSION_INFORMATION or
     NO_SESSION), log in again and retry that call ONCE. Betfair refuses a
     request with a session error before acting on it, so retrying a
     place_orders call cannot double-place a bet. Any other error (network,
     rate limit, bad params) is re-raised untouched, exactly as before.

  2. keep_alive. If Betfair rejects the keep-alive (the token is dead),
     log in again instead of failing silently.

Re-login attempts are throttled: after a FAILED attempt, no new attempt
for RELOGIN_COOLDOWN_SECONDS, so a Betfair outage can't become a login
storm. When re-login fails the original error is re-raised, so callers
keep their existing error handling and alerts.

get_client() in src/betfair_auth.py installs this on every client, so the
daemon, daily_report and verify_bet all get it.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Optional

from betfairlightweight.exceptions import APIError, KeepAliveError


log = logging.getLogger("betfair_session")


# Betfair errorCodes that mean "your session token is not valid".
SESSION_ERROR_CODES = ("INVALID_SESSION_INFORMATION", "NO_SESSION")

# Minimum gap between re-login attempts after a failed attempt.
RELOGIN_COOLDOWN_SECONDS = 60.0

_INSTALLED_FLAG = "_auto_relogin_installed"


def is_session_error(exc: BaseException) -> bool:
    """True when `exc` means the Betfair session token is invalid.

    APIError carries Betfair's JSON-RPC error body in .response; network
    failures have response=None and are NOT session errors.
    """
    if isinstance(exc, APIError):
        if not exc.response:
            return False
        body = str(exc.response)
        return any(code in body for code in SESSION_ERROR_CODES)
    return False


class _Relogin:
    """Serialised, throttled client.login_interactive()."""

    def __init__(self, client, clock: Callable[[], float] = time.monotonic) -> None:
        self._client = client
        self._clock = clock
        self._lock = threading.Lock()
        self._last_failed_at: Optional[float] = None
        self.attempts = 0

    def __call__(self, reason: str) -> bool:
        with self._lock:
            now = self._clock()
            if (
                self._last_failed_at is not None
                and now - self._last_failed_at < RELOGIN_COOLDOWN_SECONDS
            ):
                log.warning(
                    "betfair_relogin_skipped | reason=cooldown | trigger=%s", reason,
                )
                return False
            self.attempts += 1
            try:
                self._client.login_interactive()
            except Exception as e:
                self._last_failed_at = now
                log.error(
                    "betfair_relogin_failed | trigger=%s | error=%s", reason, e,
                )
                return False
            self._last_failed_at = None
            log.info("betfair_relogin_ok | trigger=%s", reason)
            return True


def install_auto_relogin(client, clock: Callable[[], float] = time.monotonic):
    """Make `client` re-login automatically when its session dies.

    Idempotent: calling it twice on the same client is a no-op.
    Returns the same client for convenience.
    """
    if getattr(client, _INSTALLED_FLAG, False):
        return client

    relogin = _Relogin(client, clock=clock)

    # --- 1. Betting endpoint --------------------------------------------
    # Every Betting method funnels through betting.request(method, params,
    # session). Wrapping that one call covers all of them.
    betting = client.betting
    original_request = betting.request

    def request_with_relogin(method, params=None, session=None):
        try:
            return original_request(method, params, session)
        except APIError as e:
            if not is_session_error(e):
                raise
            log.warning(
                "betfair_session_invalid | method=%s | action=relogin_and_retry",
                method,
            )
            if not relogin(reason=f"betting:{method}"):
                raise
            result = original_request(method, params, session)
            log.info("betfair_retry_ok | method=%s", method)
            return result

    betting.request = request_with_relogin

    # --- 2. keep_alive ----------------------------------------------------
    original_keep_alive = client.keep_alive

    def keep_alive_with_relogin(*args, **kwargs):
        try:
            return original_keep_alive(*args, **kwargs)
        except KeepAliveError as e:
            # Betfair answered but refused the keep-alive: the token is dead.
            log.warning(
                "betfair_keepalive_rejected | error=%s | action=relogin", e,
            )
            if not relogin(reason="keep_alive"):
                raise
            return None

    client.keep_alive = keep_alive_with_relogin

    client._relogin = relogin
    setattr(client, _INSTALLED_FLAG, True)
    log.info("betfair_auto_relogin_installed")
    return client
