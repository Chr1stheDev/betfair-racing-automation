"""
M4 item 1 verification: find_place_market correctly disambiguates the
per-race Place market from same-meeting siblings via runner-roster overlap.

Replay reference: Lingfield 12 May 2026 16:15 race. The buggy
find_place_market returned Place market 1.258017380 for all 6 each-way
tips at this race, but that market's runners (Arc Zoosve, The Truant,
Bulldog Spirit, An Bradan Feasa, Mio Amico, Polling Day) belong to a
DIFFERENT race at the same Lingfield meeting. The actual 16:15 tipped
horses (Inside Story, Grey Force, Lovethiswayagain, Rogue Impact,
Roccobear) never matched, causing the 90%+ each-way degradation across M3.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from src.betfair_markets import MarketMatch, find_place_market


# ---------------------------------------------------------------------------
# Mock helpers (mimic betfairlightweight MarketCatalogue shape)
# ---------------------------------------------------------------------------

def _make_runner(selection_id, runner_name):
    return SimpleNamespace(selection_id=selection_id, runner_name=runner_name)


def _make_event(event_id, venue):
    return SimpleNamespace(id=event_id, venue=venue)


def _make_market(market_id, venue, event_id, start_time, runner_names):
    return SimpleNamespace(
        market_id=market_id,
        market_name="To Be Placed",
        market_start_time=start_time,
        event=_make_event(event_id, venue),
        runners=[
            _make_runner(1000 + i, name)
            for i, name in enumerate(runner_names)
        ],
    )


class _MockBetting:
    def __init__(self, catalogue):
        self._catalogue = catalogue

    def list_market_catalogue(self, **kwargs):
        return self._catalogue


class _MockClient:
    def __init__(self, catalogue):
        self.betting = _MockBetting(catalogue)


# ---------------------------------------------------------------------------
# Lingfield 12 May 2026 fixtures
# ---------------------------------------------------------------------------

LINGFIELD_MEETING_EVENT_ID = "LINGFIELD_2026_05_12"

WIN_16_15_RUNNERS = [
    "Inside Story",
    "Grey Force",
    "Lovethiswayagain",
    "Rogue Impact",
    "Roccobear",
]

# The wrong Place market the buggy code returned for all 6 EW tips at 16:15.
# Its runners belong to a different race at the same Lingfield meeting.
WRONG_PLACE_MARKET_RUNNERS = [
    "Arc Zoosve",
    "The Truant",
    "Bulldog Spirit",
    "An Bradan Feasa",
    "Mio Amico",
    "Polling Day",
]

LINGFIELD_16_15_UTC = datetime(2026, 5, 12, 16, 15, tzinfo=timezone.utc)
LINGFIELD_14_30_UTC = datetime(2026, 5, 12, 14, 30, tzinfo=timezone.utc)
LINGFIELD_15_00_UTC = datetime(2026, 5, 12, 15, 0, tzinfo=timezone.utc)


def _win_market_16_15() -> MarketMatch:
    return MarketMatch(
        market_id="1.WIN_16_15",
        market_name="To Win",
        venue="Lingfield",
        start_time=LINGFIELD_16_15_UTC,
        runners=[
            {"selection_id": 2000 + i, "runner_name": name}
            for i, name in enumerate(WIN_16_15_RUNNERS)
        ],
        event_id=LINGFIELD_MEETING_EVENT_ID,
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_replay_lingfield_bug_returns_none_when_only_wrong_place_market_exists():
    """
    Exact M3 bug replay: the only Place market at the meeting in the
    catalogue belongs to a different race. New code must refuse to pick
    it (return None) rather than silently mis-trading.
    """
    catalogue = [
        _make_market(
            market_id="1.258017380",
            venue="Lingfield",
            event_id=LINGFIELD_MEETING_EVENT_ID,
            start_time=LINGFIELD_14_30_UTC,
            runner_names=WRONG_PLACE_MARKET_RUNNERS,
        ),
    ]
    client = _MockClient(catalogue)
    assert find_place_market(client, _win_market_16_15()) is None


def test_finds_correct_place_market_when_present_among_siblings():
    """
    Healthy case: meeting catalogue contains both the wrong sibling market
    (which the old code would have picked via catalogue[0]) and the actual
    16:15 Place market. New code picks the roster-matching one.
    """
    correct_place = _make_market(
        market_id="1.CORRECT_16_15_PLACE",
        venue="Lingfield",
        event_id=LINGFIELD_MEETING_EVENT_ID,
        start_time=LINGFIELD_16_15_UTC,
        runner_names=WIN_16_15_RUNNERS,
    )
    wrong_place = _make_market(
        market_id="1.258017380",
        venue="Lingfield",
        event_id=LINGFIELD_MEETING_EVENT_ID,
        start_time=LINGFIELD_14_30_UTC,
        runner_names=WRONG_PLACE_MARKET_RUNNERS,
    )
    # Put the wrong one first - this is exactly what catalogue[0] would have
    # returned under the old code.
    client = _MockClient([wrong_place, correct_place])
    result = find_place_market(client, _win_market_16_15())
    assert result is not None
    assert result.market_id == "1.CORRECT_16_15_PLACE"


def test_empty_catalogue_returns_none():
    """No Place markets at the meeting at all."""
    client = _MockClient([])
    assert find_place_market(client, _win_market_16_15()) is None


def test_handles_one_late_scratch_within_slack():
    """
    Late scratch: Place market has 4 of the 5 Win runners. Within
    PLACE_MIN_ROSTER_OVERLAP_SLACK=2, should still resolve.
    """
    place_with_scratch = _make_market(
        market_id="1.WITH_SCRATCH",
        venue="Lingfield",
        event_id=LINGFIELD_MEETING_EVENT_ID,
        start_time=LINGFIELD_16_15_UTC,
        runner_names=WIN_16_15_RUNNERS[:-1],
    )
    client = _MockClient([place_with_scratch])
    result = find_place_market(client, _win_market_16_15())
    assert result is not None
    assert result.market_id == "1.WITH_SCRATCH"


def test_picks_closer_start_time_when_multiple_have_same_overlap():
    """
    Tie-break: two Place markets both fully overlap with Win roster (rare
    in practice), the one closer in start_time wins.
    """
    near_in_time = _make_market(
        market_id="1.NEAR_TIME",
        venue="Lingfield",
        event_id=LINGFIELD_MEETING_EVENT_ID,
        start_time=LINGFIELD_16_15_UTC,
        runner_names=WIN_16_15_RUNNERS,
    )
    far_in_time = _make_market(
        market_id="1.FAR_TIME",
        venue="Lingfield",
        event_id=LINGFIELD_MEETING_EVENT_ID,
        start_time=LINGFIELD_14_30_UTC,
        runner_names=WIN_16_15_RUNNERS,
    )
    # Put far first to ensure tie-break is used, not order.
    client = _MockClient([far_in_time, near_in_time])
    result = find_place_market(client, _win_market_16_15())
    assert result is not None
    assert result.market_id == "1.NEAR_TIME"


def test_returns_none_when_meeting_has_place_markets_for_other_races_only():
    """
    The 16:15 race itself has no Place market (small field), but other
    races at the meeting do. Must return None, not silently pick one.
    """
    other_1 = _make_market(
        market_id="1.OTHER_1",
        venue="Lingfield",
        event_id=LINGFIELD_MEETING_EVENT_ID,
        start_time=LINGFIELD_14_30_UTC,
        runner_names=["Horse A", "Horse B", "Horse C", "Horse D", "Horse E"],
    )
    other_2 = _make_market(
        market_id="1.OTHER_2",
        venue="Lingfield",
        event_id=LINGFIELD_MEETING_EVENT_ID,
        start_time=LINGFIELD_15_00_UTC,
        runner_names=WRONG_PLACE_MARKET_RUNNERS,
    )
    client = _MockClient([other_1, other_2])
    assert find_place_market(client, _win_market_16_15()) is None
