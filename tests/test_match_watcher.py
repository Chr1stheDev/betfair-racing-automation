"""
Unit tests for src/match_watcher.py.

Covers MatchWatcherState (in-memory and file-backed) and
update_csv_classification. poll_once and periodic_match_watcher are
not unit-tested — both require non-trivial Betfair client mocking and
are smoke-tested during validation week.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from src.match_classifier import MATCHED_PREPLAY, MATCHED_IN_PLAY, NEVER_MATCHED
from src.match_watcher import (
    MatchWatcherState,
    WatchEntry,
    update_csv_classification,
)
from src.odds_gate import DECISION_FIELDS


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _state(tmp_path: Path) -> MatchWatcherState:
    return MatchWatcherState(path=tmp_path / "classifier_state.json")


def _write_csv(path: Path, rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=DECISION_FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def _row(market_id: str, selection_id: int, placement_odds: float, **overrides) -> dict:
    base = {f: "" for f in DECISION_FIELDS}
    base.update({
        "timestamp_utc": "2026-05-09T18:00:00+00:00",
        "tipster": "TestTipster",
        "race_date": "2026-05-09",
        "race_time": "21:00",
        "track": "Southwell",
        "horse": "TestHorse",
        "bet_type": "WIN",
        "advised_odds": "5.0",
        "placement_odds": str(placement_odds),
        "betfair_back_odds": "5.0",
        "stake_aud": "2.0",
        "market_id": market_id,
        "selection_id": str(selection_id),
        "persistence": "KEEP_IN_PLAY",
        "decision": "PLACE",
        "reason": "test",
        "match_status": "",
        "classified_at_utc": "",
    })
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# MatchWatcherState
# ---------------------------------------------------------------------------

def test_state_starts_empty(tmp_path):
    s = _state(tmp_path)
    assert len(s) == 0
    assert s.snapshot() == []


def test_add_creates_entry(tmp_path):
    s = _state(tmp_path)
    added = s.add("1.234", 567, 6.6, "2026-05-09T18:00:00+00:00")
    assert added is True
    assert len(s) == 1
    snap = s.snapshot()
    assert snap[0].market_id == "1.234"
    assert snap[0].selection_id == 567
    assert snap[0].placement_odds == 6.6
    assert snap[0].max_back_preplay == 0.0
    assert snap[0].max_back_in_play == 0.0


def test_add_is_idempotent_on_same_triple(tmp_path):
    s = _state(tmp_path)
    s.add("1.234", 567, 6.6, "2026-05-09T18:00:00+00:00")
    added = s.add("1.234", 567, 6.6, "2026-05-09T19:00:00+00:00")
    assert added is False
    assert len(s) == 1


def test_add_distinguishes_different_placement_odds(tmp_path):
    """Same market+selection, different placement_odds — two entries.
    Realistic when two tipsters quote different advised odds for the
    same horse and round to different ticks."""
    s = _state(tmp_path)
    s.add("1.234", 567, 6.6, "2026-05-09T18:00:00+00:00")
    s.add("1.234", 567, 7.0, "2026-05-09T18:00:00+00:00")
    assert len(s) == 2


def test_update_increases_preplay_max_when_not_in_play(tmp_path):
    s = _state(tmp_path)
    s.add("1.234", 567, 6.6, "2026-05-09T18:00:00+00:00")
    s.update("1.234", 567, 6.6, observed_back=5.5, in_play=False, polled_at_utc="t1")
    s.update("1.234", 567, 6.6, observed_back=6.4, in_play=False, polled_at_utc="t2")
    s.update("1.234", 567, 6.6, observed_back=6.0, in_play=False, polled_at_utc="t3")
    snap = s.snapshot()
    assert snap[0].max_back_preplay == 6.4  # max of seen
    assert snap[0].max_back_in_play == 0.0
    assert snap[0].last_polled_at == "t3"


def test_update_routes_in_play_observations_correctly(tmp_path):
    s = _state(tmp_path)
    s.add("1.234", 567, 6.6, "2026-05-09T18:00:00+00:00")
    s.update("1.234", 567, 6.6, observed_back=6.4, in_play=False, polled_at_utc="t1")
    s.update("1.234", 567, 6.6, observed_back=8.0, in_play=True, polled_at_utc="t2")
    s.update("1.234", 567, 6.6, observed_back=7.0, in_play=True, polled_at_utc="t3")
    snap = s.snapshot()
    assert snap[0].max_back_preplay == 6.4
    assert snap[0].max_back_in_play == 8.0  # max of in-play observations


def test_update_no_op_when_entry_not_watched(tmp_path):
    """update on a non-existent triple should not raise or create rows."""
    s = _state(tmp_path)
    s.update("1.999", 999, 9.9, observed_back=10.0, in_play=False, polled_at_utc="t1")
    assert len(s) == 0


def test_remove_returns_true_when_entry_existed(tmp_path):
    s = _state(tmp_path)
    s.add("1.234", 567, 6.6, "2026-05-09T18:00:00+00:00")
    assert s.remove("1.234", 567, 6.6) is True
    assert len(s) == 0


def test_remove_returns_false_when_entry_missing(tmp_path):
    s = _state(tmp_path)
    assert s.remove("1.234", 567, 6.6) is False


def test_persistence_round_trip(tmp_path):
    """Save state, reload from disk, observe identical entries."""
    path = tmp_path / "classifier_state.json"
    s1 = MatchWatcherState(path=path)
    s1.add("1.234", 567, 6.6, "2026-05-09T18:00:00+00:00")
    s1.update("1.234", 567, 6.6, observed_back=6.0, in_play=False, polled_at_utc="t1")

    s2 = MatchWatcherState(path=path)
    snap = s2.snapshot()
    assert len(snap) == 1
    assert snap[0].market_id == "1.234"
    assert snap[0].selection_id == 567
    assert snap[0].placement_odds == 6.6
    assert snap[0].max_back_preplay == 6.0
    assert snap[0].last_polled_at == "t1"


def test_snapshot_returns_independent_copies(tmp_path):
    """Mutating a snapshot entry must not affect the underlying state."""
    s = _state(tmp_path)
    s.add("1.234", 567, 6.6, "2026-05-09T18:00:00+00:00")
    snap = s.snapshot()
    snap[0].max_back_preplay = 999.0  # mutate
    fresh = s.snapshot()
    assert fresh[0].max_back_preplay == 0.0  # unchanged


def test_corrupt_state_file_loads_as_empty(tmp_path):
    """A malformed JSON file must not crash the watcher; treat as empty."""
    path = tmp_path / "classifier_state.json"
    path.write_text("{not valid json", encoding="utf-8")
    s = MatchWatcherState(path=path)
    assert len(s) == 0


# ---------------------------------------------------------------------------
# update_csv_classification
# ---------------------------------------------------------------------------

def test_csv_update_writes_match_status_to_matching_row(tmp_path):
    csv_path = tmp_path / "decisions.csv"
    _write_csv(csv_path, [_row("1.234", 567, 6.6)])

    n = update_csv_classification(
        market_id="1.234",
        selection_id=567,
        placement_odds=6.6,
        match_status=MATCHED_PREPLAY,
        classified_at_utc="2026-05-09T20:00:00+00:00",
        csv_path=csv_path,
    )
    assert n == 1
    rows = list(csv.DictReader(csv_path.open(encoding="utf-8")))
    assert rows[0]["match_status"] == MATCHED_PREPLAY
    assert rows[0]["classified_at_utc"] == "2026-05-09T20:00:00+00:00"


def test_csv_update_handles_multi_tipster_duplicates(tmp_path):
    """Two tipsters → two CSV rows with the same triple → both update."""
    csv_path = tmp_path / "decisions.csv"
    _write_csv(csv_path, [
        _row("1.234", 567, 6.6, tipster="TipsterA"),
        _row("1.234", 567, 6.6, tipster="TipsterB"),
        _row("1.999", 999, 9.9, tipster="TipsterC"),  # control: untouched
    ])

    n = update_csv_classification(
        market_id="1.234",
        selection_id=567,
        placement_odds=6.6,
        match_status=MATCHED_IN_PLAY,
        classified_at_utc="t",
        csv_path=csv_path,
    )
    assert n == 2
    rows = list(csv.DictReader(csv_path.open(encoding="utf-8")))
    assert rows[0]["match_status"] == MATCHED_IN_PLAY
    assert rows[1]["match_status"] == MATCHED_IN_PLAY
    assert rows[2]["match_status"] == ""  # control row untouched


def test_csv_update_skips_already_classified_rows(tmp_path):
    """Idempotent: a row that already has a match_status is left alone
    so daemon-restart re-classification doesn't clobber existing data."""
    csv_path = tmp_path / "decisions.csv"
    _write_csv(csv_path, [
        _row("1.234", 567, 6.6, match_status=MATCHED_PREPLAY,
             classified_at_utc="earlier"),
    ])

    n = update_csv_classification(
        market_id="1.234",
        selection_id=567,
        placement_odds=6.6,
        match_status=NEVER_MATCHED,
        classified_at_utc="later",
        csv_path=csv_path,
    )
    assert n == 0
    rows = list(csv.DictReader(csv_path.open(encoding="utf-8")))
    assert rows[0]["match_status"] == MATCHED_PREPLAY
    assert rows[0]["classified_at_utc"] == "earlier"


def test_csv_update_returns_zero_when_csv_missing(tmp_path):
    n = update_csv_classification(
        market_id="1.234",
        selection_id=567,
        placement_odds=6.6,
        match_status=MATCHED_PREPLAY,
        classified_at_utc="t",
        csv_path=tmp_path / "nonexistent.csv",
    )
    assert n == 0


def test_csv_update_returns_zero_when_no_matches(tmp_path):
    csv_path = tmp_path / "decisions.csv"
    _write_csv(csv_path, [_row("1.234", 567, 6.6)])

    n = update_csv_classification(
        market_id="9.999",
        selection_id=111,
        placement_odds=2.0,
        match_status=MATCHED_PREPLAY,
        classified_at_utc="t",
        csv_path=csv_path,
    )
    assert n == 0
    rows = list(csv.DictReader(csv_path.open(encoding="utf-8")))
    assert rows[0]["match_status"] == ""
