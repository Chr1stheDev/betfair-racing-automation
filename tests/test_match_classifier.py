"""Unit tests for src/match_classifier.py — pure logic, no network."""

import pytest

from src.match_classifier import (
    MATCHED_IN_PLAY,
    MATCHED_PREPLAY,
    NEVER_MATCHED,
    UNCLASSIFIED,
    VALID_MATCH_STATUSES,
    classify_match,
)


# ---------------------------------------------------------------------------
# Match phase classification
# ---------------------------------------------------------------------------

def test_matches_preplay_when_preplay_max_above_placement():
    assert classify_match(6.6, max_back_preplay=7.0, max_back_in_play=0.0) == MATCHED_PREPLAY


def test_matches_preplay_at_equal_price_boundary():
    """Boundary: equal price counts as a match (>= rule)."""
    assert classify_match(6.6, 6.6, 5.0) == MATCHED_PREPLAY


def test_matches_in_play_when_preplay_below_but_in_play_above():
    assert classify_match(6.6, 6.0, 7.0) == MATCHED_IN_PLAY


def test_matches_in_play_at_equal_price_boundary():
    assert classify_match(6.6, 6.0, 6.6) == MATCHED_IN_PLAY


def test_never_matched_when_both_below():
    assert classify_match(6.6, 6.0, 6.0) == NEVER_MATCHED


def test_never_matched_when_no_in_play_data_and_preplay_below():
    """Race didn't go in-play (cancelled, suspended early). Preplay below."""
    assert classify_match(6.6, 6.0, 0.0) == NEVER_MATCHED


def test_preplay_takes_priority_when_both_phases_would_match():
    """A real bet fills at the earliest matching price; if preplay would
    have hit it, classify as PREPLAY even if in-play also exceeded the
    placement price."""
    assert classify_match(6.6, 7.0, 8.0) == MATCHED_PREPLAY


def test_zero_placement_odds_always_matches_preplay():
    """Defensive: placement_odds=0 means any back price matches.
    Shouldn't happen in practice (odds_gate clamps to >= 1.01)."""
    assert classify_match(0.0, 0.0, 0.0) == MATCHED_PREPLAY


def test_valid_match_statuses_set_contains_all_four():
    assert MATCHED_PREPLAY in VALID_MATCH_STATUSES
    assert MATCHED_IN_PLAY in VALID_MATCH_STATUSES
    assert NEVER_MATCHED in VALID_MATCH_STATUSES
    assert UNCLASSIFIED in VALID_MATCH_STATUSES
    assert len(VALID_MATCH_STATUSES) == 4
