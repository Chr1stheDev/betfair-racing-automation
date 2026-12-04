"""Unit tests for src/betfair_markets.py — pure functions only.

Network-touching code (find_market, find_place_market against a real
Betfair client) is covered by smoke tests against live Betfair. These
tests cover the helpers, the runner-matching logic, and find_place_market
against a mocked client — all of which should never break regardless of
network state.
"""

from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from src.betfair_markets import (
    AmbiguousRunnerError,
    MarketMatch,
    RunnerNotFoundError,
    _country_code,
    _market_window,
    _normalize_horse,
    _parse_race_time,
    _venue_matches,
    find_place_market,
    find_runner,
)
from src.parser import Tip


# ---------------------------------------------------------------------------
# Helpers used to build minimal Tips, MarketMatches, and Betfair-like fakes
# without touching the parser or the live client.
# ---------------------------------------------------------------------------

def _tip(track="Southwell", race_time="14:20", horse="Test Horse") -> Tip:
    return Tip(
        tipster="Tester",
        race_date=date(2026, 4, 28),
        race_time=race_time,
        track=track,
        horse=horse,
        stake_units=5,
        stake_total=10,
        advised_odds=5.0,
        bookmaker="Betfair",
        raw_text="",
    )


def _market(runners) -> MarketMatch:
    return MarketMatch(
        market_id="1.1",
        market_name="test",
        venue="Southwell",
        start_time=datetime(2026, 4, 28, 14, 20, tzinfo=timezone.utc),
        runners=runners,
    )


def _fake_catalogue_market(*, market_id, event_id, runners,
                           market_name="To Be Placed", venue="Southwell",
                           start_time=None):
    """Build a MagicMock that quacks like a betfairlightweight MarketCatalogue:
    market_id, market_name, market_start_time on the top object; event.id
    and event.venue nested on .event; runners as a list of objects with
    .selection_id and .runner_name."""
    if start_time is None:
        start_time = datetime(2026, 4, 28, 14, 20, tzinfo=timezone.utc)

    m = MagicMock()
    m.market_id = market_id
    m.market_name = market_name
    m.market_start_time = start_time
    m.event = MagicMock()
    m.event.id = event_id
    m.event.venue = venue
    m.runners = []
    for selection_id, runner_name in runners:
        r = MagicMock()
        r.selection_id = selection_id
        r.runner_name = runner_name
        m.runners.append(r)
    return m


def _fake_client(catalogue_response):
    """Build a Betfair client mock whose betting.list_market_catalogue returns
    the given list. Intended for unit tests of find_place_market."""
    client = MagicMock()
    client.betting.list_market_catalogue.return_value = catalogue_response
    return client


# ---------------------------------------------------------------------------
# Country routing
# ---------------------------------------------------------------------------

def test_country_code_uk_track():
    assert _country_code("Southwell") == "GB"
    assert _country_code("southwell") == "GB"
    assert _country_code("  Southwell  ") == "GB"


def test_country_code_irish_track():
    assert _country_code("Punchestown") == "IE"
    assert _country_code("Leopardstown") == "IE"


def test_country_code_unknown_defaults_to_gb():
    assert _country_code("Mars Racecourse") == "GB"


# ---------------------------------------------------------------------------
# Time window
# ---------------------------------------------------------------------------

def test_parse_race_time_returns_utc():
    """Tipstrr's 14:20 BST = 13:20 UTC on 2026-04-28 (BST in effect)."""
    tip = _tip(race_time="14:20")
    dt = _parse_race_time(tip)
    assert dt.tzinfo == timezone.utc
    assert dt.hour == 13 and dt.minute == 20
    assert dt.date() == date(2026, 4, 28)


def test_market_window_is_centred_and_symmetric():
    """Window is +/- 5 minutes around the BST->UTC converted race time."""
    tip = _tip(race_time="14:20")  # 13:20 UTC
    start, end = _market_window(tip)
    assert (end - start).total_seconds() == 600
    centre = _parse_race_time(tip)
    assert start == centre - timedelta(minutes=5)
    assert end == centre + timedelta(minutes=5)

def test_parse_race_time_handles_gmt_winter():
    """In January (GMT, no DST), local 14:20 == 14:20 UTC."""
    tip = Tip(
        tipster="Tester",
        race_date=date(2026, 1, 15),
        race_time="14:20",
        track="Southwell",
        horse="Test",
        stake_units=5,
        stake_total=10,
        advised_odds=5.0,
        bookmaker="Betfair",
        raw_text="",
    )
    dt = _parse_race_time(tip)
    assert dt.hour == 14 and dt.minute == 20


# ---------------------------------------------------------------------------
# Venue matching
# ---------------------------------------------------------------------------

def test_venue_matches_exact():
    assert _venue_matches("Southwell", "Southwell")


def test_venue_matches_case_insensitive():
    assert _venue_matches("southwell", "SOUTHWELL")


def test_venue_matches_betfair_suffix():
    assert _venue_matches("Newmarket", "Newmarket (July)")


def test_venue_matches_rejects_unrelated():
    assert not _venue_matches("Southwell", "Doncaster")


# ---------------------------------------------------------------------------
# Horse normalization
# ---------------------------------------------------------------------------

def test_normalize_horse_strips_country_suffix():
    assert _normalize_horse("Eldeyaar (IRE)") == "eldeyaar"
    assert _normalize_horse("Frankel (GB)") == "frankel"
    assert _normalize_horse("Some Horse (USA)") == "some horse"


def test_normalize_horse_strips_punctuation_and_case():
    assert _normalize_horse("St. James's Palace") == "st jamess palace"
    assert _normalize_horse("ST JAMES'S PALACE") == "st jamess palace"


def test_normalize_horse_collapses_whitespace():
    assert _normalize_horse("  Two   Words  ") == "two words"


# ---------------------------------------------------------------------------
# Runner lookup
# ---------------------------------------------------------------------------

def test_find_runner_exact_match_scores_100():
    market = _market([
        {"selection_id": 1, "runner_name": "Northern Empire"},
        {"selection_id": 2, "runner_name": "Other Horse"},
    ])
    result = find_runner(market, "Northern Empire")
    assert result.selection_id == 1
    assert result.match_score == 100


def test_find_runner_strips_country_suffix():
    market = _market([
        {"selection_id": 1, "runner_name": "Eldeyaar (IRE)"},
        {"selection_id": 2, "runner_name": "Other Horse"},
    ])
    result = find_runner(market, "Eldeyaar")
    assert result.selection_id == 1
    assert result.match_score == 100


def test_find_runner_case_insensitive():
    market = _market([
        {"selection_id": 1, "runner_name": "Northern Empire"},
    ])
    result = find_runner(market, "NORTHERN EMPIRE")
    assert result.selection_id == 1


def test_find_runner_punctuation_variant():
    market = _market([
        {"selection_id": 1, "runner_name": "St. James's Palace"},
    ])
    result = find_runner(market, "St James's Palace")
    assert result.selection_id == 1
    assert result.match_score == 100


def test_find_runner_raises_on_no_match():
    market = _market([
        {"selection_id": 1, "runner_name": "Completely Different"},
        {"selection_id": 2, "runner_name": "Another One"},
    ])
    with pytest.raises(RunnerNotFoundError):
        find_runner(market, "Northern Empire")


def test_find_runner_raises_on_ambiguous():
    # Query doesn't match either name exactly, forcing the fuzzy path.
    # Both candidates score similarly close, triggering the ambiguity guard.
    market = _market([
        {"selection_id": 1, "runner_name": "Royal Charger"},
        {"selection_id": 2, "runner_name": "Royal Chargee"},
    ])
    with pytest.raises(AmbiguousRunnerError):
        find_runner(market, "Royal Charge")


# ---------------------------------------------------------------------------
# Place market lookup (find_place_market against a mocked Betfair client)
#
# The detailed disambiguation logic (roster overlap, start_time tie-break,
# the Lingfield 12 May 16:15 bug replay, late-scratch slack, small-field
# handling) is exercised in tests/test_find_place_market.py. What remains
# here is a single interop test confirming that the MarketMatch returned
# by find_place_market is shaped correctly for find_runner to consume.
# ---------------------------------------------------------------------------

def test_find_runner_works_on_place_market_via_find_place_market():
    """End-to-end interop: find_place_market produces a MarketMatch that
    find_runner can consume unchanged. Confirms the dict-shape contract
    and that the each-way Place leg can resolve runners using the same
    fuzzy-match pipeline as the Win leg."""
    win_market = MarketMatch(
        market_id="1.win",
        market_name="To Win",
        venue="Southwell",
        start_time=datetime(2026, 4, 28, 14, 20, tzinfo=timezone.utc),
        runners=[
            {"selection_id": 201, "runner_name": "Edgewell"},
            {"selection_id": 202, "runner_name": "Petty Cash"},
            {"selection_id": 203, "runner_name": "Mahler Moon"},
        ],
        event_id="32999999",
    )
    fake = _fake_catalogue_market(
        market_id="1.999",
        event_id="32999999",
        runners=[
            (101, "Edgewell"),
            (102, "Petty Cash"),
            (103, "Mahler Moon"),
        ],
    )
    client = _fake_client([fake])

    place_market = find_place_market(client, win_market)
    assert place_market is not None

    runner = find_runner(place_market, "Edgewell")
    assert runner.selection_id == 101
    assert runner.runner_name == "Edgewell"
    assert runner.match_score == 100
