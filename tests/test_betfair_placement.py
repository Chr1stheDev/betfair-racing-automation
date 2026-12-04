"""Unit tests for src/betfair_placement.py.

Mocks the betfairlightweight client so tests run offline. Verifies the
four outcome paths (success, API failure, instruction failure, exception),
the deterministic customer_order_ref, the pure-BSP order shape
(orderType=MARKET_ON_CLOSE, liability = stake, no price sent), and the
error categorisation flags.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional
from unittest.mock import MagicMock

import pytest

from src.betfair_placement import (
    CRITICAL_ERROR_CODES,
    CUSTOMER_ORDER_REF_HASH_LEN,
    CUSTOMER_ORDER_REF_PREFIX,
    CUSTOMER_STRATEGY_REF,
    TERMINAL_ERROR_CODES,
    PlacementResult,
    make_customer_order_ref,
    place_real_order,
)


@dataclass
class FakeInstructionReport:
    status: str
    error_code: Optional[str] = None
    bet_id: Optional[str] = None


@dataclass
class FakePlaceOrdersResponse:
    status: str
    error_code: Optional[str] = None
    place_instruction_reports: List[FakeInstructionReport] = None


def _make_client(
    response: Optional[FakePlaceOrdersResponse] = None,
    raises: Optional[Exception] = None,
) -> MagicMock:
    client = MagicMock()
    if raises is not None:
        client.betting.place_orders.side_effect = raises
    else:
        client.betting.place_orders.return_value = response
    return client


# ---------------------------------------------------------------------------
# make_customer_order_ref
# ---------------------------------------------------------------------------

def test_customer_order_ref_deterministic():
    a = make_customer_order_ref("evt1", "1.123", 456, "WIN")
    b = make_customer_order_ref("evt1", "1.123", 456, "WIN")
    assert a == b


def test_customer_order_ref_differs_per_natural_key():
    base = make_customer_order_ref("evt1", "1.123", 456, "WIN")
    assert base != make_customer_order_ref("evt2", "1.123", 456, "WIN")
    assert base != make_customer_order_ref("evt1", "1.999", 456, "WIN")
    assert base != make_customer_order_ref("evt1", "1.123", 999, "WIN")
    assert base != make_customer_order_ref("evt1", "1.123", 456, "PLACE")


def test_customer_order_ref_format():
    ref = make_customer_order_ref("evt1", "1.123", 456, "WIN")
    assert ref.startswith(CUSTOMER_ORDER_REF_PREFIX)
    assert len(ref) == len(CUSTOMER_ORDER_REF_PREFIX) + CUSTOMER_ORDER_REF_HASH_LEN
    assert len(ref) <= 32
    allowed = set("abcdef0123456789-")
    assert set(ref) <= allowed | set(CUSTOMER_ORDER_REF_PREFIX)


# ---------------------------------------------------------------------------
# place_real_order — success
# ---------------------------------------------------------------------------

def test_place_real_order_success_returns_bet_id():
    resp = FakePlaceOrdersResponse(
        status="SUCCESS",
        place_instruction_reports=[
            FakeInstructionReport(status="SUCCESS", bet_id="324567890"),
        ],
    )
    client = _make_client(response=resp)
    result = place_real_order(
        client,
        event_id="evt1", market_id="1.234567", selection_id=12345,
        stake_aud=25.0, bet_type="WIN", price=9.0,
    )
    assert result.bet_id == "324567890"
    assert result.placement_status == "accepted"
    assert result.is_success is True
    assert result.is_critical is False
    assert result.error_code is None


def test_place_real_order_passes_strategy_ref_and_market_id():
    resp = FakePlaceOrdersResponse(
        status="SUCCESS",
        place_instruction_reports=[FakeInstructionReport(status="SUCCESS", bet_id="1")],
    )
    client = _make_client(response=resp)
    place_real_order(
        client,
        event_id="evt1", market_id="1.999", selection_id=42,
        stake_aud=10.0, bet_type="WIN", price=9.0,
    )
    call_kwargs = client.betting.place_orders.call_args.kwargs
    assert call_kwargs["market_id"] == "1.999"
    assert call_kwargs["customer_strategy_ref"] == CUSTOMER_STRATEGY_REF


def test_place_real_order_passes_deterministic_customer_order_ref():
    resp = FakePlaceOrdersResponse(
        status="SUCCESS",
        place_instruction_reports=[FakeInstructionReport(status="SUCCESS", bet_id="1")],
    )
    client = _make_client(response=resp)
    place_real_order(
        client,
        event_id="evt1", market_id="1.234", selection_id=42,
        stake_aud=10.0, bet_type="WIN", price=9.0,
    )
    instr = client.betting.place_orders.call_args.kwargs["instructions"][0]
    expected_ref = make_customer_order_ref("evt1", "1.234", 42, "WIN")
    assert instr.get("customerOrderRef") == expected_ref


def test_place_real_order_sends_pure_bsp_order():
    """Client decision 2026-10-11: every bet goes straight to BSP. orderType is
    MARKET_ON_CLOSE, liability = stake, and no limit price is sent
    (no attempt at the advised odds first)."""
    resp = FakePlaceOrdersResponse(
        status="SUCCESS",
        place_instruction_reports=[FakeInstructionReport(status="SUCCESS", bet_id="1")],
    )
    client = _make_client(response=resp)
    place_real_order(
        client,
        event_id="evt1", market_id="1.234", selection_id=42,
        stake_aud=17.0, bet_type="WIN", price=6.8,
    )
    instr = client.betting.place_orders.call_args.kwargs["instructions"][0]
    assert instr["orderType"] == "MARKET_ON_CLOSE"
    assert instr["side"] == "BACK"
    assert instr["selectionId"] == 42
    assert instr["marketOnCloseOrder"] == {"liability": 17.0}
    assert "limitOrder" not in instr
    assert "limitOnCloseOrder" not in instr
    # The advised price must not leak into the order anywhere.
    assert "6.8" not in str(instr)


def test_place_real_order_works_without_price():
    """price is optional (log context only); BSP placement must not need it."""
    resp = FakePlaceOrdersResponse(
        status="SUCCESS",
        place_instruction_reports=[FakeInstructionReport(status="SUCCESS", bet_id="77")],
    )
    client = _make_client(response=resp)
    result = place_real_order(
        client,
        event_id="evt1", market_id="1.234", selection_id=42,
        stake_aud=25.0, bet_type="WIN",
    )
    assert result.is_success is True
    assert result.bet_id == "77"
    instr = client.betting.place_orders.call_args.kwargs["instructions"][0]
    assert instr["orderType"] == "MARKET_ON_CLOSE"
    assert instr["marketOnCloseOrder"] == {"liability": 25.0}


# ---------------------------------------------------------------------------
# place_real_order — API-level failure
# ---------------------------------------------------------------------------

def test_place_real_order_api_failure_returns_rejected():
    resp = FakePlaceOrdersResponse(
        status="FAILURE", error_code="INVALID_APP_KEY", place_instruction_reports=[],
    )
    client = _make_client(response=resp)
    result = place_real_order(
        client,
        event_id="evt1", market_id="1.234", selection_id=42,
        stake_aud=25.0, bet_type="WIN", price=9.0,
    )
    assert result.bet_id is None
    assert result.placement_status == "rejected"
    assert result.error_code == "INVALID_APP_KEY"
    assert result.is_success is False
    assert result.is_critical is True


# ---------------------------------------------------------------------------
# place_real_order — instruction-level failure
# ---------------------------------------------------------------------------

def test_place_real_order_instruction_failure_returns_rejected():
    resp = FakePlaceOrdersResponse(
        status="SUCCESS",
        place_instruction_reports=[
            FakeInstructionReport(status="FAILURE", error_code="INSUFFICIENT_FUNDS"),
        ],
    )
    client = _make_client(response=resp)
    result = place_real_order(
        client,
        event_id="evt1", market_id="1.234", selection_id=42,
        stake_aud=25.0, bet_type="WIN", price=9.0,
    )
    assert result.bet_id is None
    assert result.placement_status == "rejected"
    assert result.error_code == "INSUFFICIENT_FUNDS"
    assert result.is_critical is True


def test_place_real_order_terminal_error_not_critical():
    resp = FakePlaceOrdersResponse(
        status="SUCCESS",
        place_instruction_reports=[
            FakeInstructionReport(
                status="FAILURE", error_code="MARKET_NOT_OPEN_FOR_BETTING",
            ),
        ],
    )
    client = _make_client(response=resp)
    result = place_real_order(
        client,
        event_id="evt1", market_id="1.234", selection_id=42,
        stake_aud=25.0, bet_type="WIN", price=9.0,
    )
    assert result.placement_status == "rejected"
    assert result.is_critical is False
    assert result.is_terminal is True


def test_place_real_order_no_instruction_reports_returns_error():
    resp = FakePlaceOrdersResponse(status="SUCCESS", place_instruction_reports=[])
    client = _make_client(response=resp)
    result = place_real_order(
        client,
        event_id="evt1", market_id="1.234", selection_id=42,
        stake_aud=25.0, bet_type="WIN", price=9.0,
    )
    assert result.placement_status == "error"
    assert result.error_code == "NO_INSTRUCTION_REPORT"


# ---------------------------------------------------------------------------
# place_real_order — exception
# ---------------------------------------------------------------------------

def test_place_real_order_exception_returns_error_no_raise():
    client = _make_client(raises=RuntimeError("connection refused"))
    result = place_real_order(
        client,
        event_id="evt1", market_id="1.234", selection_id=42,
        stake_aud=25.0, bet_type="WIN", price=9.0,
    )
    assert result.bet_id is None
    assert result.placement_status == "error"
    assert result.error_code == "EXCEPTION"
    assert "connection refused" in (result.error_msg or "")
    assert result.is_success is False


def test_place_real_order_exception_msg_truncated():
    long_msg = "x" * 5000
    client = _make_client(raises=RuntimeError(long_msg))
    result = place_real_order(
        client,
        event_id="evt1", market_id="1.234", selection_id=42,
        stake_aud=25.0, bet_type="WIN", price=9.0,
    )
    assert len(result.error_msg or "") <= 500


# ---------------------------------------------------------------------------
# PlacementResult invariants
# ---------------------------------------------------------------------------

def test_placement_result_is_success_requires_bet_id_and_accepted_status():
    r = PlacementResult(bet_id=None, placement_status="accepted",
                        error_code=None, error_msg=None)
    assert r.is_success is False
    r = PlacementResult(bet_id="123", placement_status="rejected",
                        error_code="X", error_msg=None)
    assert r.is_success is False
    r = PlacementResult(bet_id="123", placement_status="accepted",
                        error_code=None, error_msg=None)
    assert r.is_success is True


@pytest.mark.parametrize("code", sorted(CRITICAL_ERROR_CODES))
def test_critical_error_codes_set_is_critical(code):
    r = PlacementResult(bet_id=None, placement_status="rejected",
                        error_code=code, error_msg=None)
    assert r.is_critical is True


@pytest.mark.parametrize("code", sorted(TERMINAL_ERROR_CODES))
def test_terminal_error_codes_set_is_terminal_not_critical(code):
    r = PlacementResult(bet_id=None, placement_status="rejected",
                        error_code=code, error_msg=None)
    assert r.is_terminal is True
    assert r.is_critical is False


def test_place_real_order_response_parse_error_returns_error_no_raise():
    """If the response object raises on attribute access (an unexpected
    betfairlightweight shape), place_real_order must return an error
    result, not crash the caller. This is the 2026-05-20 bug: the real
    PlaceOrders object had no `instruction_reports` attribute, and the
    AttributeError propagated up and killed handle_tip."""
    class ExplodingResponse:
        @property
        def status(self):
            raise AttributeError("unexpected response shape")

    client = MagicMock()
    client.betting.place_orders.return_value = ExplodingResponse()
    result = place_real_order(
        client,
        event_id="evt1", market_id="1.234", selection_id=42,
        stake_aud=25.0, bet_type="WIN", price=9.0,
    )
    assert result.placement_status == "error"
    assert result.error_code == "RESPONSE_PARSE_ERROR"
    assert result.is_success is False
