"""
Pre-race vs in-play match classification (M3 contract metric).

Given a placed bet (placement_odds) and observed best-back prices on
Betfair, retrospectively determines which phase of the market — if any —
the bet would have matched in.

Match phases:
- MATCHED_PREPLAY: Betfair preplay max back >= placement_odds. The
  back bet would have been hit before the race went in-play.
- MATCHED_IN_PLAY: preplay never reached placement_odds, but in-play
  did. KEEP IN PLAY persistence carries the unmatched portion from
  preplay into in-play, so this is a valid match phase.
- NEVER_MATCHED: max back never reached placement_odds in either
  phase. The bet would have remained unmatched and voided at race off
  (under KEEP IN PLAY semantics) or at market suspension.
- UNCLASSIFIED (""): the row hasn't been classified yet. This is the
  default for newly-logged decisions and for legacy rows that pre-date
  classifier infrastructure.

This module is intentionally split from the polling/network code:
classify_match is a pure function from observed prices to a match
status, easily unit-testable. The polling task and CSV write-back live
in src/match_watcher.py (M3-2.2).
"""

from __future__ import annotations

from dataclasses import dataclass


# CSV match_status values. Stored as plain strings for CSV compatibility.
MATCHED_PREPLAY = "MATCHED_PREPLAY"
MATCHED_IN_PLAY = "MATCHED_IN_PLAY"
NEVER_MATCHED = "NEVER_MATCHED"
UNCLASSIFIED = ""

VALID_MATCH_STATUSES = {
    MATCHED_PREPLAY,
    MATCHED_IN_PLAY,
    NEVER_MATCHED,
    UNCLASSIFIED,
}


def classify_match(
    placement_odds: float,
    max_back_preplay: float,
    max_back_in_play: float,
) -> str:
    """
    Determine which match phase a bet at placement_odds would have hit.

    placement_odds:     the price the bet was placed at (post tick-round).
    max_back_preplay:   highest best-back price observed on the runner
                        during preplay. Use 0.0 if no data.
    max_back_in_play:   highest best-back price observed during in-play.
                        Use 0.0 if the market never went in-play or no
                        in-play data was captured.

    Returns: one of MATCHED_PREPLAY, MATCHED_IN_PLAY, NEVER_MATCHED.

    A back bet at price P matches when current best back >= P. KEEP IN
    PLAY persistence carries the unmatched portion through to in-play,
    so we check preplay first (earliest fill wins), then in-play, then
    declare no match.
    """
    if max_back_preplay >= placement_odds:
        return MATCHED_PREPLAY
    if max_back_in_play >= placement_odds:
        return MATCHED_IN_PLAY
    return NEVER_MATCHED


@dataclass(frozen=True)
class MatchOutcome:
    """Classification result for a single bet, ready to write to CSV."""
    match_status: str
    classified_at_utc: str
    max_back_preplay_observed: float
    max_back_in_play_observed: float
