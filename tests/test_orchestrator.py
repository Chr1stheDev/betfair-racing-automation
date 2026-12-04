"""Unit tests for src/orchestrator.py.

All Betfair-touching functions (find_market, find_place_market,
find_runner, fetch_back_odds, log_decision) are patched at the
src.orchestrator namespace so handle_tip runs against deterministic
fakes. No network, no real CSV writes.
"""

from datetime import date, datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from src.betfair_markets import (
    AmbiguousRunnerError,
    MarketMatch,
    MarketNotFoundError,
    RunnerMatch,
    RunnerNotFoundError,
)
from src.odds_gate import (
    BET_TYPE_EACH_WAY_PLACE_LEG,
    BET_TYPE_EACH_WAY_WIN_LEG,
    BET_TYPE_WIN,
)
from src.orchestrator import SessionKeeper, handle_tip
from src.parser import Tip
from src.pending_placements import PendingPlacementsState, PendingReason


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

def _tip(is_each_way: bool = False) -> Tip:
    return Tip(
        tipster="Tester",
        race_date=date(2026, 5, 5),
        race_time="17:42",
        track="Hereford",
        horse="Edgewell",
        stake_units=1,
        stake_total=1,
        advised_odds=8.0,
        bookmaker="bet365",
        raw_text="",
        is_each_way=is_each_way,
    )


def _win_market() -> MarketMatch:
    return MarketMatch(
        market_id="1.WIN",
        market_name="Win",
        venue="Hereford",
        start_time=datetime(2026, 5, 5, 16, 42, tzinfo=timezone.utc),
        runners=[],
        event_id="32999999",
    )


def _place_market() -> MarketMatch:
    return MarketMatch(
        market_id="1.PLACE",
        market_name="To Be Placed",
        venue="Hereford",
        start_time=datetime(2026, 5, 5, 16, 42, tzinfo=timezone.utc),
        runners=[],
        event_id="32999999",
    )


def _runner(selection_id: int = 111) -> RunnerMatch:
    return RunnerMatch(
        selection_id=selection_id, runner_name="Edgewell", match_score=100,
    )


def _session() -> SessionKeeper:
    s = MagicMock(spec=SessionKeeper)
    return s


# ---------------------------------------------------------------------------
# Straight Win (tip.is_each_way is False)
# ---------------------------------------------------------------------------

@patch("src.orchestrator.log_decision")
@patch("src.orchestrator.fetch_back_odds")
@patch("src.orchestrator.find_runner")
@patch("src.orchestrator.find_market")
def test_handle_tip_straight_win_returns_one_record(
    mock_find_market, mock_find_runner, mock_fetch_back_odds, mock_log_decision,
):
    mock_find_market.return_value = _win_market()
    mock_find_runner.return_value = _runner(111)
    mock_fetch_back_odds.return_value = 8.5

    records = handle_tip(_tip(is_each_way=False), MagicMock(), _session(), stake=2.0)

    assert len(records) == 1
    assert records[0].bet_type == BET_TYPE_WIN
    assert records[0].selection_id == 111
    assert mock_log_decision.call_count == 1


@patch("src.orchestrator.log_decision")
@patch("src.orchestrator.fetch_back_odds")
@patch("src.orchestrator.find_runner")
@patch("src.orchestrator.find_place_market")
@patch("src.orchestrator.find_market")
def test_handle_tip_straight_win_does_not_resolve_place_leg(
    mock_find_market, mock_find_place_market, mock_find_runner,
    mock_fetch_back_odds, mock_log_decision,
):
    """Defensive: non-EW tips must not call find_place_market. Saves a
    Betfair API round-trip per straight-Win tip and avoids spurious
    Place-leg log noise."""
    mock_find_market.return_value = _win_market()
    mock_find_runner.return_value = _runner(111)
    mock_fetch_back_odds.return_value = 8.5

    records = handle_tip(_tip(is_each_way=False), MagicMock(), _session(), stake=2.0)

    assert len(records) == 1
    assert mock_find_place_market.call_count == 0


# ---------------------------------------------------------------------------
# Each-way: full Place context, returns 2 records
# ---------------------------------------------------------------------------

@patch("src.orchestrator.log_decision")
@patch("src.orchestrator.fetch_back_odds")
@patch("src.orchestrator.find_runner")
@patch("src.orchestrator.find_place_market")
@patch("src.orchestrator.find_market")
@pytest.mark.skip(reason="EW dropped 2026-05-20 win-only pivot; dormant behind try_place_tip skip, kept for revival")
def test_handle_tip_each_way_full_context_returns_two_records(
    mock_find_market, mock_find_place_market, mock_find_runner,
    mock_fetch_back_odds, mock_log_decision,
):
    mock_find_market.return_value = _win_market()
    mock_find_place_market.return_value = _place_market()
    # find_runner called twice: Win market then Place market — different sel_ids
    mock_find_runner.side_effect = [_runner(111), _runner(222)]
    # fetch_back_odds called twice: Win market then Place market
    mock_fetch_back_odds.side_effect = [8.5, 1.40]

    records = handle_tip(_tip(is_each_way=True), MagicMock(), _session(), stake=2.0)

    assert len(records) == 2
    assert records[0].bet_type == BET_TYPE_EACH_WAY_WIN_LEG
    assert records[1].bet_type == BET_TYPE_EACH_WAY_PLACE_LEG
    assert records[0].selection_id == 111
    assert records[1].selection_id == 222
    assert records[0].market_id == "1.WIN"
    assert records[1].market_id == "1.PLACE"
    assert mock_log_decision.call_count == 2


# ---------------------------------------------------------------------------
# Each-way: M4 param 5 pending registration for retryable conditions
# (replaces M3 "degrade to Win-only" paths: no Win-only fallback under M4)
# ---------------------------------------------------------------------------

@patch("src.orchestrator.log_decision")
@patch("src.orchestrator.fetch_back_odds")
@patch("src.orchestrator.find_runner")
@patch("src.orchestrator.find_place_market")
@patch("src.orchestrator.find_market")
@pytest.mark.skip(reason="EW dropped 2026-05-20 win-only pivot; dormant behind try_place_tip skip, kept for revival")
def test_handle_tip_each_way_no_place_market_registers_pending(
    mock_find_market, mock_find_place_market, mock_find_runner,
    mock_fetch_back_odds, mock_log_decision, tmp_path, caplog,
):
    """Place market not yet open: register the WHOLE tip as pending.
    Win leg is NOT placed alone (M4 param 5: no Win-only fallback).
    The pending sweep retries every PLACE_RETRY_INTERVAL_SECONDS until
    both legs resolve or the race goes off."""
    mock_find_market.return_value = _win_market()
    mock_find_place_market.return_value = None
    mock_find_runner.return_value = _runner(111)
    mock_fetch_back_odds.return_value = 8.5
    pending_state = PendingPlacementsState(path=tmp_path / "pending.json")

    with caplog.at_level("INFO"):
        records = handle_tip(
            _tip(is_each_way=True), MagicMock(), _session(), stake=2.0,
            pending_state=pending_state,
        )

    assert records == []
    assert mock_log_decision.call_count == 0
    assert len(pending_state) == 1
    assert pending_state.snapshot()[0].last_reason == PendingReason.PLACE_MARKET_NOT_FOUND.value
    assert "place_market_pending" in caplog.text
    assert "tip_pending_registered" in caplog.text


@patch("src.orchestrator.log_decision")
@patch("src.orchestrator.fetch_back_odds")
@patch("src.orchestrator.find_runner")
@patch("src.orchestrator.find_place_market")
@patch("src.orchestrator.find_market")
@pytest.mark.skip(reason="EW dropped 2026-05-20 win-only pivot; dormant behind try_place_tip skip, kept for revival")
def test_handle_tip_each_way_win_market_not_bsp_registers_pending(
    mock_find_market, mock_find_place_market, mock_find_runner,
    mock_fetch_back_odds, mock_log_decision, tmp_path, caplog,
):
    """Win market exists but isn't BSP-eligible. Register pending and
    bail out before resolving the runner: find_runner / fetch_back_odds
    / find_place_market are all NOT called."""
    win_market_non_bsp = MarketMatch(
        market_id="1.WIN",
        market_name="Win",
        venue="Hereford",
        start_time=datetime(2026, 5, 5, 16, 42, tzinfo=timezone.utc),
        runners=[],
        event_id="32999999",
        bsp_market=False,
    )
    mock_find_market.return_value = win_market_non_bsp
    pending_state = PendingPlacementsState(path=tmp_path / "pending.json")

    with caplog.at_level("INFO"):
        records = handle_tip(
            _tip(is_each_way=True), MagicMock(), _session(), stake=2.0,
            pending_state=pending_state,
        )

    assert records == []
    assert mock_log_decision.call_count == 0
    assert len(pending_state) == 1
    assert pending_state.snapshot()[0].last_reason == PendingReason.WIN_MARKET_NOT_BSP_ELIGIBLE.value
    assert mock_find_runner.call_count == 0
    assert mock_fetch_back_odds.call_count == 0
    assert mock_find_place_market.call_count == 0


@patch("src.orchestrator.log_decision")
@patch("src.orchestrator.fetch_back_odds")
@patch("src.orchestrator.find_runner")
@patch("src.orchestrator.find_place_market")
@patch("src.orchestrator.find_market")
@pytest.mark.skip(reason="EW dropped 2026-05-20 win-only pivot; dormant behind try_place_tip skip, kept for revival")
def test_handle_tip_each_way_place_market_not_bsp_registers_pending(
    mock_find_market, mock_find_place_market, mock_find_runner,
    mock_fetch_back_odds, mock_log_decision, tmp_path, caplog,
):
    """Place market exists but isn't BSP-eligible. Register pending; do
    not place the Win leg either (M4 param 5)."""
    place_market_non_bsp = MarketMatch(
        market_id="1.PLACE",
        market_name="To Be Placed",
        venue="Hereford",
        start_time=datetime(2026, 5, 5, 16, 42, tzinfo=timezone.utc),
        runners=[],
        event_id="32999999",
        bsp_market=False,
    )
    mock_find_market.return_value = _win_market()
    mock_find_place_market.return_value = place_market_non_bsp
    mock_find_runner.return_value = _runner(111)
    mock_fetch_back_odds.return_value = 8.5
    pending_state = PendingPlacementsState(path=tmp_path / "pending.json")

    with caplog.at_level("INFO"):
        records = handle_tip(
            _tip(is_each_way=True), MagicMock(), _session(), stake=2.0,
            pending_state=pending_state,
        )

    assert records == []
    assert mock_log_decision.call_count == 0
    assert len(pending_state) == 1
    assert pending_state.snapshot()[0].last_reason == PendingReason.PLACE_MARKET_NOT_BSP_ELIGIBLE.value


# ---------------------------------------------------------------------------
# Each-way: hard failures skip entirely (no pending entry, no records)
# Per M4 param 5: no Win-only fallback even when retry can't recover
# ---------------------------------------------------------------------------

@patch("src.orchestrator.log_decision")
@patch("src.orchestrator.fetch_back_odds")
@patch("src.orchestrator.find_runner")
@patch("src.orchestrator.find_place_market")
@patch("src.orchestrator.find_market")
@pytest.mark.skip(reason="EW dropped 2026-05-20 win-only pivot; dormant behind try_place_tip skip, kept for revival")
def test_handle_tip_each_way_place_runner_not_found_skips_no_pending(
    mock_find_market, mock_find_place_market, mock_find_runner,
    mock_fetch_back_odds, mock_log_decision, tmp_path, caplog,
):
    """find_runner succeeds on the Win market but raises on the Place
    market. Runner won't appear via retry, so this is a hard failure —
    skip the tip entirely, no records, no pending entry."""
    mock_find_market.return_value = _win_market()
    mock_find_place_market.return_value = _place_market()
    mock_find_runner.side_effect = [
        _runner(111),
        RunnerNotFoundError("place runner not found"),
    ]
    mock_fetch_back_odds.return_value = 8.5
    pending_state = PendingPlacementsState(path=tmp_path / "pending.json")

    with caplog.at_level("WARNING"):
        records = handle_tip(
            _tip(is_each_way=True), MagicMock(), _session(), stake=2.0,
            pending_state=pending_state,
        )

    assert records == []
    assert mock_log_decision.call_count == 0
    assert len(pending_state) == 0
    assert "place_leg_skipped" in caplog.text
    assert "place_runner_resolution_failed" in caplog.text


@patch("src.orchestrator.log_decision")
@patch("src.orchestrator.fetch_back_odds")
@patch("src.orchestrator.find_runner")
@patch("src.orchestrator.find_place_market")
@patch("src.orchestrator.find_market")
@pytest.mark.skip(reason="EW dropped 2026-05-20 win-only pivot; dormant behind try_place_tip skip, kept for revival")
def test_handle_tip_each_way_place_back_ladder_empty_skips_no_pending(
    mock_find_market, mock_find_place_market, mock_find_runner,
    mock_fetch_back_odds, mock_log_decision, tmp_path, caplog,
):
    """Place market and runner resolve, but fetch_back_odds returns None
    (empty back ladder). Hard failure — skip entirely, no pending entry."""
    mock_find_market.return_value = _win_market()
    mock_find_place_market.return_value = _place_market()
    mock_find_runner.side_effect = [_runner(111), _runner(222)]
    mock_fetch_back_odds.side_effect = [8.5, None]
    pending_state = PendingPlacementsState(path=tmp_path / "pending.json")

    with caplog.at_level("WARNING"):
        records = handle_tip(
            _tip(is_each_way=True), MagicMock(), _session(), stake=2.0,
            pending_state=pending_state,
        )

    assert records == []
    assert mock_log_decision.call_count == 0
    assert len(pending_state) == 0
    assert "place_leg_skipped" in caplog.text
    assert "place_back_ladder_empty" in caplog.text


# ---------------------------------------------------------------------------
# Win-leg failures still produce empty list (no CSV row)
# ---------------------------------------------------------------------------

@patch("src.orchestrator.log_decision")
@patch("src.orchestrator.find_market")
def test_handle_tip_win_leg_market_not_found_returns_empty(
    mock_find_market, mock_log_decision, caplog,
):
    mock_find_market.side_effect = MarketNotFoundError("no market in window")

    with caplog.at_level("WARNING"):
        records = handle_tip(_tip(is_each_way=False), MagicMock(), _session(), stake=2.0)

    assert records == []
    assert mock_log_decision.call_count == 0
    assert "market_not_found" in caplog.text
