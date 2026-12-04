"""Unit tests for src/odds_gate.py — pure logic, no network."""

from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from src.betfair_markets import MarketMatch, RunnerMatch
from src.odds_gate import (
    BET_TYPE_EACH_WAY_PLACE_LEG,
    BET_TYPE_EACH_WAY_WIN_LEG,
    BET_TYPE_WIN,
    PERSISTENCE_MARKET_ON_CLOSE,
    evaluate,
    log_decision,
    round_up_to_tick,
)
from src.parser import Tip


def _tip(advised_odds=5.0) -> Tip:
    return Tip(
        tipster="Tester",
        race_date=date(2026, 4, 28),
        race_time="14:20",
        track="Southwell",
        horse="Test Horse",
        stake_units=5,
        stake_total=10,
        advised_odds=advised_odds,
        bookmaker="Betfair",
        raw_text="",
    )


def _ew_tip(advised_odds=8.00) -> Tip:
    return Tip(
        tipster="Tester",
        race_date=date(2026, 5, 5),
        race_time="17:42",
        track="Hereford",
        horse="Edgewell",
        stake_units=1,
        stake_total=1,
        advised_odds=advised_odds,
        bookmaker="bet365",
        raw_text="",
        is_each_way=True,
    )


def _market() -> MarketMatch:
    return MarketMatch(
        market_id="1.WIN",
        market_name="test",
        venue="Southwell",
        start_time=datetime(2026, 4, 28, 14, 20, tzinfo=timezone.utc),
        runners=[],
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


def _runner() -> RunnerMatch:
    return RunnerMatch(selection_id=42, runner_name="Test Horse", match_score=100)


def _place_runner() -> RunnerMatch:
    return RunnerMatch(selection_id=999, runner_name="Edgewell", match_score=100)


# ---------------------------------------------------------------------------
# Tick rounding (client spec: round UP)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("input_price,expected", [
    # Already-valid ticks should be unchanged
    (1.01, 1.01),
    (2.00, 2.00),
    (2.10, 2.10),
    (3.05, 3.05),
    (4.00, 4.00),
    (6.00, 6.00),
    (8.20, 8.20),
    (10.00, 10.00),
    (13.00, 13.00),
    (15.50, 15.50),
    # Round-up cases — the client's example and similar
    (6.50, 6.60),
    (7.50, 7.60),
    (8.50, 8.60),
    (9.50, 9.60),
    (4.33, 4.40),
    (2.63, 2.64),
    # Cross-range boundaries
    (1.999, 2.00),
    (3.999, 4.00),
    (5.999, 6.00),
    (9.999, 10.00),
    # Higher ranges
    (25.50, 26.00),
    (45.50, 46.00),
    # Below min and above max — clamp
    (0.50, 1.01),
    (1.00, 1.01),
    (1500.00, 1000.00),
])
def test_round_up_to_tick(input_price, expected):
    assert round_up_to_tick(input_price) == pytest.approx(expected, abs=0.001)


# ---------------------------------------------------------------------------
# Straight-Win evaluate (returns list of length 1)
# ---------------------------------------------------------------------------

def test_evaluate_always_places_when_betfair_above_advised():
    records = evaluate(_tip(5.0), _market(), _runner(), win_betfair_odds=6.0, stake_aud=2.0)
    assert len(records) == 1
    assert records[0].decision == "PLACE"
    assert records[0].persistence == PERSISTENCE_MARKET_ON_CLOSE
    assert records[0].bet_type == BET_TYPE_WIN


def test_evaluate_always_places_when_betfair_below_advised():
    """Per the client's spec: place even when Betfair < advised — KEEP IN PLAY waits."""
    records = evaluate(_tip(5.0), _market(), _runner(), win_betfair_odds=3.5, stake_aud=2.0)
    assert len(records) == 1
    assert records[0].decision == "PLACE"
    assert records[0].persistence == PERSISTENCE_MARKET_ON_CLOSE


def test_evaluate_always_places_when_no_liquidity():
    """Per the client's spec: place even with empty back ladder — KEEP IN PLAY waits."""
    records = evaluate(_tip(5.0), _market(), _runner(), win_betfair_odds=None, stake_aud=2.0)
    assert len(records) == 1
    assert records[0].decision == "PLACE"
    assert records[0].persistence == PERSISTENCE_MARKET_ON_CLOSE
    assert records[0].betfair_back_odds is None


def test_evaluate_uses_rounded_up_placement_odds():
    """Advised 6.50 must round to 6.60 (6.50 isn't a valid tick in 6-10 range)."""
    records = evaluate(_tip(6.50), _market(), _runner(), win_betfair_odds=4.0, stake_aud=2.0)
    assert records[0].advised_odds == 6.50
    assert records[0].placement_odds == pytest.approx(6.60, abs=0.001)


def test_evaluate_keeps_already_valid_advised_odds():
    """Advised 13.00 is already a valid tick (10-20 range, 0.50 inc)."""
    records = evaluate(_tip(13.00), _market(), _runner(), win_betfair_odds=10.0, stake_aud=2.0)
    assert records[0].placement_odds == pytest.approx(13.00, abs=0.001)


def test_evaluate_records_betfair_back_for_reference():
    records = evaluate(_tip(5.0), _market(), _runner(), win_betfair_odds=4.2, stake_aud=2.0)
    assert records[0].betfair_back_odds == 4.2


def test_evaluate_carries_stake_through():
    records = evaluate(_tip(5.0), _market(), _runner(), win_betfair_odds=5.0, stake_aud=7.5)
    assert records[0].stake_aud == 7.5


# ---------------------------------------------------------------------------
# Each-way evaluate (returns list of length 2 when Place context complete)
# ---------------------------------------------------------------------------

def test_evaluate_each_way_returns_two_records_with_full_place_context():
    records = evaluate(
        _ew_tip(8.00), _market(), _runner(), win_betfair_odds=8.50, stake_aud=2.0,
        place_market=_place_market(), place_runner=_place_runner(),
        place_betfair_odds=1.40,
    )
    assert len(records) == 2


def test_evaluate_each_way_win_leg_first_place_leg_second():
    records = evaluate(
        _ew_tip(8.00), _market(), _runner(), win_betfair_odds=8.50, stake_aud=2.0,
        place_market=_place_market(), place_runner=_place_runner(),
        place_betfair_odds=1.40,
    )
    assert records[0].bet_type == BET_TYPE_EACH_WAY_WIN_LEG
    assert records[1].bet_type == BET_TYPE_EACH_WAY_PLACE_LEG


def test_evaluate_each_way_win_leg_uses_advised_odds_rounded_up():
    """Win leg keeps the existing rule: placement_odds = round_up(advised)."""
    records = evaluate(
        _ew_tip(8.00), _market(), _runner(), win_betfair_odds=9.0, stake_aud=2.0,
        place_market=_place_market(), place_runner=_place_runner(),
        place_betfair_odds=1.40,
    )
    assert records[0].advised_odds == 8.00
    assert records[0].placement_odds == pytest.approx(8.00, abs=0.001)
    assert records[0].betfair_back_odds == 9.0


def test_evaluate_each_way_place_leg_priced_at_betfair_back_rounded_up():
    """Q2: Place leg uses Betfair best back on Place market, rounded UP to tick.
    Place market trades much shorter than Win — using advised here would
    never match in M4 live."""
    records = evaluate(
        _ew_tip(8.00), _market(), _runner(), win_betfair_odds=9.0, stake_aud=2.0,
        place_market=_place_market(), place_runner=_place_runner(),
        place_betfair_odds=1.43,
    )
    assert records[1].placement_odds == pytest.approx(1.43, abs=0.001)
    assert records[1].betfair_back_odds == 1.43


def test_evaluate_each_way_place_leg_rounds_up_subtick_betfair_back():
    """Defensive: even though Betfair quantises to ticks, third-party feeds
    occasionally send fractional prices. Round UP to the next valid tick."""
    records = evaluate(
        _ew_tip(8.00), _market(), _runner(), win_betfair_odds=9.0, stake_aud=2.0,
        place_market=_place_market(), place_runner=_place_runner(),
        place_betfair_odds=1.405,  # not a valid 0.01 tick
    )
    assert records[1].placement_odds == pytest.approx(1.41, abs=0.001)


def test_evaluate_each_way_place_leg_advised_carries_tip_advised():
    """Place row's advised_odds column carries tip.advised_odds (Win-side)
    for audit. The actual price we'd place at on the Place market lives
    in placement_odds. Joining legs on (tipster, race, horse) gives
    auditors the full picture."""
    records = evaluate(
        _ew_tip(8.00), _market(), _runner(), win_betfair_odds=9.0, stake_aud=2.0,
        place_market=_place_market(), place_runner=_place_runner(),
        place_betfair_odds=1.40,
    )
    assert records[1].advised_odds == 8.00


def test_evaluate_each_way_each_leg_gets_half_stake():
    """M4 param 1: total stake split 50/50, each leg gets stake/2. EW tip commits 1x stake total exposure, not 2x as in M3."""
    records = evaluate(
        _ew_tip(8.00), _market(), _runner(), win_betfair_odds=9.0, stake_aud=2.0,
        place_market=_place_market(), place_runner=_place_runner(),
        place_betfair_odds=1.40,
    )
    assert records[0].stake_aud == 1.0  # half of stake_aud=2.0 per M4 param 1
    assert records[1].stake_aud == 1.0  # half of stake_aud=2.0 per M4 param 1


def test_evaluate_each_way_uses_correct_market_and_selection_per_leg():
    """Win leg references win market_id + win selection_id; Place leg
    references place market_id + place selection_id. Crossing them in
    M4 live would bet on the wrong market entirely."""
    win_market = MarketMatch(
        market_id="1.WIN", market_name="WIN", venue="Hereford",
        start_time=datetime(2026, 5, 5, 16, 42, tzinfo=timezone.utc),
        runners=[], event_id="32999999",
    )
    win_runner = RunnerMatch(selection_id=111, runner_name="Edgewell", match_score=100)
    place_market = MarketMatch(
        market_id="1.PLACE", market_name="To Be Placed", venue="Hereford",
        start_time=datetime(2026, 5, 5, 16, 42, tzinfo=timezone.utc),
        runners=[], event_id="32999999",
    )
    place_runner = RunnerMatch(selection_id=222, runner_name="Edgewell", match_score=100)

    records = evaluate(
        _ew_tip(8.00), win_market, win_runner, win_betfair_odds=9.0, stake_aud=2.0,
        place_market=place_market, place_runner=place_runner,
        place_betfair_odds=1.40,
    )
    assert records[0].market_id == "1.WIN"
    assert records[0].selection_id == 111
    assert records[1].market_id == "1.PLACE"
    assert records[1].selection_id == 222


def test_evaluate_each_way_persistence_market_on_close_on_both_legs():
    records = evaluate(
        _ew_tip(8.00), _market(), _runner(), win_betfair_odds=9.0, stake_aud=2.0,
        place_market=_place_market(), place_runner=_place_runner(),
        place_betfair_odds=1.40,
    )
    assert records[0].persistence == PERSISTENCE_MARKET_ON_CLOSE
    assert records[1].persistence == PERSISTENCE_MARKET_ON_CLOSE


def test_evaluate_each_way_decision_place_on_both_legs():
    records = evaluate(
        _ew_tip(8.00), _market(), _runner(), win_betfair_odds=9.0, stake_aud=2.0,
        place_market=_place_market(), place_runner=_place_runner(),
        place_betfair_odds=1.40,
    )
    assert records[0].decision == "PLACE"
    assert records[1].decision == "PLACE"


# ---------------------------------------------------------------------------
# Each-way: graceful degradation when Place context is missing
# ---------------------------------------------------------------------------

def test_evaluate_each_way_degrades_to_win_only_when_no_place_market():
    records = evaluate(
        _ew_tip(8.00), _market(), _runner(), win_betfair_odds=9.0, stake_aud=2.0,
        place_market=None, place_runner=_place_runner(),
        place_betfair_odds=1.40,
    )
    assert len(records) == 1
    assert records[0].bet_type == BET_TYPE_EACH_WAY_WIN_LEG


def test_evaluate_each_way_degrades_to_win_only_when_no_place_runner():
    records = evaluate(
        _ew_tip(8.00), _market(), _runner(), win_betfair_odds=9.0, stake_aud=2.0,
        place_market=_place_market(), place_runner=None,
        place_betfair_odds=1.40,
    )
    assert len(records) == 1
    assert records[0].bet_type == BET_TYPE_EACH_WAY_WIN_LEG


def test_evaluate_each_way_degrades_to_win_only_when_no_place_betfair_odds():
    """Place leg can't be priced without Betfair best back — degrade rather
    than raise. Orchestrator logs the reason."""
    records = evaluate(
        _ew_tip(8.00), _market(), _runner(), win_betfair_odds=9.0, stake_aud=2.0,
        place_market=_place_market(), place_runner=_place_runner(),
        place_betfair_odds=None,
    )
    assert len(records) == 1
    assert records[0].bet_type == BET_TYPE_EACH_WAY_WIN_LEG


# ---------------------------------------------------------------------------
# Defensive: place_* args ignored when tip is NOT each-way
# ---------------------------------------------------------------------------

def test_evaluate_non_each_way_ignores_place_args():
    """Even if a caller mistakenly passes Place args for a non-EW tip,
    we must not place a Place leg. tip.is_each_way is the source of truth."""
    records = evaluate(
        _tip(5.0), _market(), _runner(), win_betfair_odds=5.0, stake_aud=2.0,
        place_market=_place_market(), place_runner=_place_runner(),
        place_betfair_odds=1.40,
    )
    assert len(records) == 1
    assert records[0].bet_type == BET_TYPE_WIN


# ---------------------------------------------------------------------------
# CSV logging
# ---------------------------------------------------------------------------

def test_log_decision_writes_header_on_first_write(tmp_path: Path):
    csv = tmp_path / "decisions.csv"
    records = evaluate(_tip(5.0), _market(), _runner(), win_betfair_odds=5.5, stake_aud=2.0)
    log_decision(records[0], csv_path=csv)
    content = csv.read_text(encoding="utf-8")
    header = content.splitlines()[0]
    assert "timestamp_utc" in header
    assert "placement_odds" in header
    assert "persistence" in header
    assert "bet_type" in header
    assert "PLACE" in content


def test_log_decision_appends_without_duplicate_header(tmp_path: Path):
    csv = tmp_path / "decisions.csv"
    records = evaluate(_tip(5.0), _market(), _runner(), win_betfair_odds=5.5, stake_aud=2.0)
    log_decision(records[0], csv_path=csv)
    log_decision(records[0], csv_path=csv)
    lines = csv.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3  # header + two rows
    assert lines.count(lines[0]) == 1


def test_log_decision_writes_bet_type_value_on_each_row(tmp_path: Path):
    """Every row carries its bet_type so downstream analytics can group
    EW legs vs straight Win without joining external data."""
    csv = tmp_path / "decisions.csv"
    records = evaluate(_tip(5.0), _market(), _runner(), win_betfair_odds=5.5, stake_aud=2.0)
    log_decision(records[0], csv_path=csv)
    lines = csv.read_text(encoding="utf-8").splitlines()
    # header + 1 row
    import csv as _csv
    rows = list(_csv.DictReader(csv.open()))
    assert rows[0]["bet_type"] == BET_TYPE_WIN


def test_log_decision_each_way_writes_two_rows_with_correct_bet_types(tmp_path: Path):
    csv = tmp_path / "decisions.csv"
    records = evaluate(
        _ew_tip(8.00), _market(), _runner(), win_betfair_odds=9.0, stake_aud=2.0,
        place_market=_place_market(), place_runner=_place_runner(),
        place_betfair_odds=1.40,
    )
    for r in records:
        log_decision(r, csv_path=csv)
    import csv as _csv
    rows = list(_csv.DictReader(csv.open()))
    assert len(rows) == 2
    assert rows[0]["bet_type"] == BET_TYPE_EACH_WAY_WIN_LEG
    assert rows[1]["bet_type"] == BET_TYPE_EACH_WAY_PLACE_LEG
