"""Unit tests for src/betfair_session.py (automatic Betfair re-login).

Uses a REAL betfairlightweight.APIClient with its HTTP layer mocked
(client.session.post), so the real BaseEndpoint.request and the real
JSON-RPC error handling run. Nothing here touches the network.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import betfairlightweight
import pytest
import requests
from betfairlightweight.exceptions import APIError, KeepAliveError, LoginError

from src import betfair_session
from src.betfair_session import install_auto_relogin, is_session_error


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _http(payload: dict, status_code: int = 200) -> MagicMock:
    r = MagicMock()
    r.status_code = status_code
    r.content = json.dumps(payload).encode("utf-8")
    r.text = json.dumps(payload)
    return r


def _jsonrpc_error(code: str) -> dict:
    """Betfair's JSON-RPC error body for an APINGException."""
    return {
        "jsonrpc": "2.0",
        "error": {
            "code": -32099,
            "message": "ANGX-0003",
            "data": {
                "APINGException": {
                    "requestUUID": "x",
                    "errorCode": code,
                    "errorDetails": "",
                },
                "exceptionname": "APINGException",
            },
        },
        "id": 1,
    }


OK_EMPTY = {"jsonrpc": "2.0", "result": [], "id": 1}
OK_PLACE = {
    "jsonrpc": "2.0",
    "result": {
        "status": "SUCCESS",
        "marketId": "1.234",
        "instructionReports": [{"status": "SUCCESS", "betId": "555"}],
    },
    "id": 1,
}


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _client(post_responses, login_side_effect=None, clock=None):
    """Real APIClient, HTTP mocked, login mocked, auto-relogin installed."""
    client = betfairlightweight.APIClient(
        username="u", password="p", app_key="k", locale="new_zealand",
    )
    client.set_session_token("old-token")
    client.session = MagicMock()
    client.session.post.side_effect = post_responses

    def fake_login(*a, **k):
        client.set_session_token("new-token")
    client.login_interactive = MagicMock(
        side_effect=login_side_effect if login_side_effect is not None else fake_login,
    )
    install_auto_relogin(client, clock=clock or Clock())
    return client


def _sent_tokens(client):
    return [c.kwargs["headers"]["X-Authentication"] for c in client.session.post.call_args_list]


# ---------------------------------------------------------------------------
# is_session_error
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("code", ["INVALID_SESSION_INFORMATION", "NO_SESSION"])
def test_session_error_codes_detected(code):
    assert is_session_error(APIError(_jsonrpc_error(code), "m", {})) is True


def test_other_api_errors_not_session_errors():
    assert is_session_error(APIError(_jsonrpc_error("TOO_MUCH_DATA"), "m", {})) is False


def test_network_error_not_session_error():
    e = APIError(None, "m", {}, requests.ConnectionError("down"))
    assert is_session_error(e) is False


def test_non_api_exception_not_session_error():
    assert is_session_error(RuntimeError("INVALID_SESSION_INFORMATION")) is False


# ---------------------------------------------------------------------------
# Betting calls
# ---------------------------------------------------------------------------

def test_expired_session_relogins_and_retries_once():
    client = _client([_http(_jsonrpc_error("INVALID_SESSION_INFORMATION")), _http(OK_EMPTY)])
    result = client.betting.list_event_types()
    assert result == []
    assert client.login_interactive.call_count == 1
    # First call used the dead token, the retry used the fresh one.
    assert _sent_tokens(client) == ["old-token", "new-token"]


def test_no_session_also_triggers_relogin():
    client = _client([_http(_jsonrpc_error("NO_SESSION")), _http(OK_EMPTY)])
    assert client.betting.list_event_types() == []
    assert client.login_interactive.call_count == 1


def test_place_orders_retried_after_relogin():
    """Session error means Betfair refused the request, so one retry is safe."""
    client = _client([_http(_jsonrpc_error("INVALID_SESSION_INFORMATION")), _http(OK_PLACE)])
    result = client.betting.place_orders(
        market_id="1.234", instructions=[{"orderType": "MARKET_ON_CLOSE"}],
        lightweight=True,
    )
    assert result["status"] == "SUCCESS"
    assert result["instructionReports"][0]["betId"] == "555"
    assert client.session.post.call_count == 2
    assert client.login_interactive.call_count == 1


def test_healthy_call_does_not_relogin():
    client = _client([_http(OK_EMPTY)])
    assert client.betting.list_event_types() == []
    assert client.login_interactive.call_count == 0
    assert client.session.post.call_count == 1


def test_other_api_error_raised_without_relogin():
    client = _client([_http(_jsonrpc_error("TOO_MUCH_DATA"))])
    with pytest.raises(APIError):
        client.betting.list_event_types()
    assert client.login_interactive.call_count == 0
    assert client.session.post.call_count == 1


def test_network_error_raised_without_relogin_or_retry():
    client = _client(requests.ConnectionError("network down"))
    with pytest.raises(APIError):
        client.betting.list_event_types()
    assert client.login_interactive.call_count == 0
    assert client.session.post.call_count == 1


def test_failed_relogin_reraises_original_error_without_retry():
    client = _client(
        [_http(_jsonrpc_error("INVALID_SESSION_INFORMATION"))],
        login_side_effect=LoginError({"status": "FAIL", "error": "INVALID_USERNAME_OR_PASSWORD"}),
    )
    with pytest.raises(APIError) as exc:
        client.betting.list_event_types()
    assert is_session_error(exc.value)
    assert client.login_interactive.call_count == 1
    assert client.session.post.call_count == 1


def test_retry_only_once_no_loop():
    client = _client([
        _http(_jsonrpc_error("INVALID_SESSION_INFORMATION")),
        _http(_jsonrpc_error("INVALID_SESSION_INFORMATION")),
    ])
    with pytest.raises(APIError):
        client.betting.list_event_types()
    assert client.login_interactive.call_count == 1
    assert client.session.post.call_count == 2


def test_cooldown_after_failed_relogin_then_recovers():
    clock = Clock()
    attempts = {"n": 0}

    def flaky_login(*a, **k):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise LoginError({"status": "FAIL", "error": "SERVICE_BUSY"})
        client.set_session_token("new-token")

    client = _client(
        [
            _http(_jsonrpc_error("INVALID_SESSION_INFORMATION")),  # call 1
            _http(_jsonrpc_error("INVALID_SESSION_INFORMATION")),  # call 2 (in cooldown)
            _http(_jsonrpc_error("INVALID_SESSION_INFORMATION")),  # call 3 (after cooldown)
            _http(OK_EMPTY),                                       # call 3 retry
        ],
        login_side_effect=flaky_login,
        clock=clock,
    )
    with pytest.raises(APIError):
        client.betting.list_event_types()          # login fails
    clock.t += 10
    with pytest.raises(APIError):
        client.betting.list_event_types()          # cooldown: no login attempt
    assert client.login_interactive.call_count == 1
    clock.t += betfair_session.RELOGIN_COOLDOWN_SECONDS
    assert client.betting.list_event_types() == []  # login ok, retry ok
    assert client.login_interactive.call_count == 2


def test_successful_relogin_does_not_block_a_later_one():
    """Cooldown applies only after FAILED logins; a session that dies
    again later must still heal immediately."""
    client = _client([
        _http(_jsonrpc_error("INVALID_SESSION_INFORMATION")), _http(OK_EMPTY),
        _http(_jsonrpc_error("NO_SESSION")), _http(OK_EMPTY),
    ])
    assert client.betting.list_event_types() == []
    assert client.betting.list_event_types() == []
    assert client.login_interactive.call_count == 2


# ---------------------------------------------------------------------------
# keep_alive
# ---------------------------------------------------------------------------

def test_keep_alive_ok_no_relogin():
    client = _client([_http({"token": "old-token", "product": "k", "status": "SUCCESS", "error": ""})])
    client.keep_alive()
    assert client.login_interactive.call_count == 0


def test_keep_alive_rejected_triggers_relogin():
    """The 2026-06-01 failure mode: keep-alive refused because the token died."""
    client = _client([_http({"token": "", "product": "k", "status": "FAIL", "error": "NO_SESSION"})])
    client.keep_alive()  # must not raise: re-login healed it
    assert client.login_interactive.call_count == 1
    assert client.session_token == "new-token"


def test_keep_alive_rejected_and_relogin_fails_raises():
    client = _client(
        [_http({"token": "", "product": "k", "status": "FAIL", "error": "NO_SESSION"})],
        login_side_effect=LoginError({"status": "FAIL", "error": "SERVICE_BUSY"}),
    )
    with pytest.raises(KeepAliveError):
        client.keep_alive()
    assert client.login_interactive.call_count == 1


def test_keep_alive_network_error_raises_without_relogin():
    client = _client(requests.ConnectionError("down"))
    with pytest.raises(APIError):
        client.keep_alive()
    assert client.login_interactive.call_count == 0


# ---------------------------------------------------------------------------
# Install / wiring
# ---------------------------------------------------------------------------

def test_install_is_idempotent():
    client = _client([_http(_jsonrpc_error("INVALID_SESSION_INFORMATION")), _http(OK_EMPTY)])
    wrapped_request = client.betting.request
    wrapped_keep_alive = client.keep_alive
    install_auto_relogin(client)
    assert client.betting.request is wrapped_request
    assert client.keep_alive is wrapped_keep_alive
    assert client.betting.list_event_types() == []
    assert client.login_interactive.call_count == 1


def test_get_client_installs_auto_relogin(monkeypatch):
    monkeypatch.setenv("BETFAIR_USERNAME", "u")
    monkeypatch.setenv("BETFAIR_PASSWORD", "p")
    monkeypatch.setenv("BETFAIR_APP_KEY", "k")
    calls = []
    monkeypatch.setattr(
        betfairlightweight.endpoints.LoginInteractive, "__call__",
        lambda self, *a, **k: calls.append(1),
    )
    from src.betfair_auth import get_client
    client = get_client()
    assert calls == [1]
    assert getattr(client, "_auto_relogin_installed", False) is True
