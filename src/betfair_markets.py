"""
Betfair market and runner lookup.

Given a parsed Tip, locate the Betfair WIN market for that race
(by date, time, track) and resolve the runner for the tip's horse.
For each-way bets, also locate the PLACE market in the same event
via find_place_market(client, win_market).

Strategy:
- Win market: filter by country + time window via API, match track locally
  with fuzzy fallback to handle Betfair venue suffixes
  (e.g. "Newmarket (July)" -> "Newmarket").
- Place market: filter by event_id (the meeting in Betfair's model) plus
  market_type_codes=["PLACE"], then disambiguate among same-meeting races
  by runner-roster overlap with the Win market (canonical race identity).
  Returns None when no Place market shares runners with the Win market
  (small fields, or no Place market for this race).
- Runner: normalize names (strip country suffix, punctuation, case),
  exact match first, fuzzy fallback at >= 85. Refuse to pick when two
  candidates score within 3 points of each other. The same find_runner
  works on both Win and Place markets — they differ in selection_ids
  but share the same runner-name set.

Time zones:
- Tipstrr alerts use UK/IE wall-clock (Europe/London or Europe/Dublin —
  same offset year-round). Betfair API expects UTC. We convert via
  zoneinfo at the boundary so DST is handled correctly.

Fail loudly on no match for the win market, with full diagnostic context.
For the place market, return None instead of raising — absence is expected
on small fields.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from rapidfuzz import fuzz

from src.parser import Tip


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_UK_TRACKS = {
    "ascot", "ayr", "bath", "beverley", "brighton", "carlisle", "catterick",
    "chelmsford", "chepstow", "chester", "doncaster", "epsom", "exeter",
    "fakenham", "ffos las", "fontwell", "goodwood", "hamilton", "haydock",
    "hereford", "hexham", "huntingdon", "kelso", "kempton", "leicester",
    "lingfield", "ludlow", "market rasen", "musselburgh", "newbury",
    "newcastle", "newmarket", "newton abbot", "nottingham", "perth",
    "plumpton", "pontefract", "redcar", "ripon", "salisbury", "sandown",
    "sedgefield", "southwell", "stratford", "taunton", "thirsk", "towcester",
    "uttoxeter", "warwick", "wetherby", "wincanton", "windsor", "wolverhampton",
    "worcester", "yarmouth", "york",
}
_IE_TRACKS = {
    "ballinrobe", "bellewstown", "clonmel", "cork", "curragh", "downpatrick",
    "down royal", "dundalk", "fairyhouse", "galway", "gowran park", "kilbeggan",
    "killarney", "leopardstown", "limerick", "listowel", "naas", "navan",
    "punchestown", "roscommon", "sligo", "thurles", "tipperary", "tramore",
    "wexford",
}

# UK and Ireland share the same DST schedule and offset (BST/IST = UTC+1).
# We use Europe/London for both — the offset is identical.
_LOCAL_TZ = ZoneInfo("Europe/London")

HORSE_RACING_EVENT_TYPE = "7"
WIN_MARKET_TYPE = "WIN"
PLACE_MARKET_TYPE = "PLACE"
TIME_WINDOW_MINUTES = 5
MAX_CATALOGUE_RESULTS = 200
PLACE_MARKET_MAX_RESULTS = 10
FUZZY_MATCH_THRESHOLD = 85

RUNNER_FUZZY_THRESHOLD = 85
RUNNER_AMBIGUITY_MARGIN = 3

# Place-market disambiguation (M4 item 1).
# Betfair event_id is meeting-level (venue + date), so a single event can
# contain many PLACE markets, one per race in the day's card. We identify
# the per-race PLACE market by runner-roster overlap with the Win market
# and tie-break by start_time. The constants below tune that logic.
PLACE_START_TIME_DRIFT_WARN_SECONDS = 60
PLACE_MIN_ROSTER_OVERLAP_SLACK = 2  # max non-overlapping runners (late scratches)

_COUNTRY_SUFFIX_RE = re.compile(r"\s*\([A-Z]{2,4}\)\s*$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class MarketLookupError(Exception):
    """Base class for market lookup failures."""


class MarketNotFoundError(MarketLookupError):
    """No Betfair market matched the Tip's (date, time, track)."""


class RunnerNotFoundError(MarketLookupError):
    """No runner in the market matched the tip's horse name."""


class AmbiguousRunnerError(MarketLookupError):
    """Multiple runners matched too closely to safely pick one."""


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class MarketMatch:
    """Resolved Betfair market for a Tip (Win or Place)."""
    market_id: str
    market_name: str
    venue: str
    start_time: datetime
    runners: list[dict[str, Any]]
    event_id: str = ""  # Betfair event id; same id on the WIN and PLACE markets
                        # within one event. Defaulted-last so existing positional
                        # constructions and test helpers stay valid;
                        # find_market and find_place_market always populate it.
    bsp_market: bool = True  # BSP eligibility from Betfair MARKET_DESCRIPTION (M4 item 2).
                             # Defaulted True so existing test fixtures stay valid;
                             # find_market and find_place_market populate it
                             # explicitly from Betfair's response.


@dataclass(frozen=True)
class RunnerMatch:
    """Resolved Betfair runner for a Tip's horse."""
    selection_id: int
    runner_name: str
    match_score: int


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _country_code(track: str) -> str:
    """Map a track name to its ISO country code. Defaults to GB."""
    t = track.lower().strip()
    if t in _IE_TRACKS:
        return "IE"
    if t in _UK_TRACKS:
        return "GB"
    return "GB"


def _parse_race_time(tip: Tip) -> datetime:
    """
    Combine tip.race_date (date) + tip.race_time (HH:MM str) and convert
    from UK/IE local wall-clock to UTC.

    Tipstrr alerts use Europe/London times year-round (BST in summer,
    GMT in winter). Betfair API expects UTC. zoneinfo handles DST.
    """
    hh, mm = tip.race_time.split(":")
    naive = datetime.combine(
        tip.race_date,
        datetime.min.time().replace(hour=int(hh), minute=int(mm)),
    )
    local = naive.replace(tzinfo=_LOCAL_TZ)
    return local.astimezone(timezone.utc)


def _market_window(tip: Tip) -> tuple[datetime, datetime]:
    """Return (start, end) UTC window for the race, +/- TIME_WINDOW_MINUTES."""
    centre = _parse_race_time(tip)
    delta = timedelta(minutes=TIME_WINDOW_MINUTES)
    return centre - delta, centre + delta


def _venue_matches(tip_track: str, betfair_venue: str) -> bool:
    """Compare tip track to Betfair venue with fuzzy fallback."""
    a = tip_track.lower().strip()
    b = betfair_venue.lower().strip()
    if a == b:
        return True
    return fuzz.partial_ratio(a, b) >= FUZZY_MATCH_THRESHOLD


def _normalize_horse(name: str) -> str:
    """Lowercase, strip country suffix, drop punctuation, collapse whitespace."""
    n = _COUNTRY_SUFFIX_RE.sub("", name)
    n = n.lower().strip()
    n = n.replace("'", "").replace(".", "")
    n = re.sub(r"\s+", " ", n)
    return n


# ---------------------------------------------------------------------------
# Win market lookup
# ---------------------------------------------------------------------------

def find_market(client, tip: Tip) -> MarketMatch:
    """
    Locate the WIN market for a Tip on Betfair.

    Raises MarketNotFoundError if no market matches the (date, time, track)
    after country + time-window filtering and fuzzy venue matching.
    """
    from betfairlightweight.filters import market_filter, time_range

    start, end = _market_window(tip)
    country = _country_code(tip.track)

    catalogue = client.betting.list_market_catalogue(
        filter=market_filter(
            event_type_ids=[HORSE_RACING_EVENT_TYPE],
            market_countries=[country],
            market_type_codes=[WIN_MARKET_TYPE],
            market_start_time=time_range(
                from_=start.isoformat(),
                to=end.isoformat(),
            ),
        ),
        market_projection=[
            "EVENT", "RUNNER_DESCRIPTION", "MARKET_START_TIME", "MARKET_DESCRIPTION",
        ],
        max_results=MAX_CATALOGUE_RESULTS,
    )

    candidates = [
        m for m in catalogue
        if _venue_matches(tip.track, m.event.venue or "")
    ]

    if not candidates:
        seen_venues = sorted({m.event.venue for m in catalogue if m.event.venue})
        raise MarketNotFoundError(
            f"No market for {tip.track} {tip.race_date} {tip.race_time} "
            f"(country={country}, window={start.isoformat()}..{end.isoformat()}). "
            f"Betfair returned {len(catalogue)} markets, venues seen: {seen_venues}"
        )

    if len(candidates) > 1:
        target = _parse_race_time(tip)
        candidates.sort(key=lambda m: abs(m.market_start_time - target))

    chosen = candidates[0]
    return MarketMatch(
        market_id=chosen.market_id,
        market_name=chosen.market_name,
        venue=chosen.event.venue,
        start_time=chosen.market_start_time,
        runners=[
            {"selection_id": r.selection_id, "runner_name": r.runner_name}
            for r in chosen.runners
        ],
        event_id=chosen.event.id,
        bsp_market=bool(getattr(getattr(chosen, "description", None), "bsp_market", True)),
    )


# ---------------------------------------------------------------------------
# Place market lookup
# ---------------------------------------------------------------------------

def find_place_market(client, win_market: MarketMatch) -> MarketMatch | None:
    """
    Locate the PLACE market matching the given Win market.

    Betfair's event_id is meeting-level (venue + date), so a single event
    can contain many PLACE markets, one per race in the day's card. We
    identify the correct PLACE market by runner-roster overlap with the
    Win market, since Win and Place legs of the same race share an
    identical runner set. start_time is used as a tie-breaker only,
    never as the primary discriminator (it is fragile to rescheduled
    races and minor time drift between Win and Place market definitions).

    Returns None when no PLACE market at the event shares enough runners
    with the Win market to be confidently identified as the same race.
    This covers both:
      - The event has no PLACE markets at all.
      - This specific race has no PLACE market (small field).
    In both cases the caller skips the place leg.
    """
    from betfairlightweight.filters import market_filter

    catalogue = client.betting.list_market_catalogue(
        filter=market_filter(
            event_ids=[win_market.event_id],
            market_type_codes=[PLACE_MARKET_TYPE],
        ),
        market_projection=[
            "EVENT", "RUNNER_DESCRIPTION", "MARKET_START_TIME", "MARKET_DESCRIPTION",
        ],
        max_results=PLACE_MARKET_MAX_RESULTS,
    )

    if not catalogue:
        return None

    win_runner_names = {
        _normalize_horse(r["runner_name"]) for r in win_market.runners
    }
    min_overlap_required = max(
        2, len(win_runner_names) - PLACE_MIN_ROSTER_OVERLAP_SLACK
    )

    # Score every candidate by roster overlap, tie-break by start_time
    # proximity to the Win market.
    scored = []
    for m in catalogue:
        place_runner_names = {
            _normalize_horse(r.runner_name) for r in m.runners
        }
        overlap = len(win_runner_names & place_runner_names)
        time_drift = abs(
            (m.market_start_time - win_market.start_time).total_seconds()
        )
        scored.append((overlap, time_drift, m))

    # Sort by overlap desc, then by time_drift asc.
    scored.sort(key=lambda t: (-t[0], t[1]))

    best_overlap, _, best = scored[0]
    if best_overlap < min_overlap_required:
        return None

    return MarketMatch(
        market_id=best.market_id,
        market_name=best.market_name,
        venue=best.event.venue,
        start_time=best.market_start_time,
        runners=[
            {"selection_id": r.selection_id, "runner_name": r.runner_name}
            for r in best.runners
        ],
        event_id=best.event.id,
        bsp_market=bool(getattr(getattr(best, "description", None), "bsp_market", True)),
    )


# ---------------------------------------------------------------------------
# Runner lookup
# ---------------------------------------------------------------------------

def find_runner(market: MarketMatch, horse_name: str) -> RunnerMatch:
    """
    Locate the runner in `market` matching `horse_name`.

    Pipeline: normalize both sides, exact match first, fuzzy fallback at
    >= RUNNER_FUZZY_THRESHOLD. If multiple runners score within
    RUNNER_AMBIGUITY_MARGIN of each other above threshold, raise
    AmbiguousRunnerError rather than guess.

    Works equally on Win and Place MarketMatch — both expose runners as
    list[dict] with the same shape; only selection_ids differ between legs.
    """
    target = _normalize_horse(horse_name)

    # Exact pass
    for r in market.runners:
        if _normalize_horse(r["runner_name"]) == target:
            return RunnerMatch(
                selection_id=r["selection_id"],
                runner_name=r["runner_name"],
                match_score=100,
            )

    # Fuzzy pass
    scored = [
        (
            fuzz.token_sort_ratio(target, _normalize_horse(r["runner_name"])),
            r,
        )
        for r in market.runners
    ]
    scored.sort(key=lambda x: x[0], reverse=True)

    top_score, top_runner = scored[0]
    if top_score < RUNNER_FUZZY_THRESHOLD:
        candidates = [(s, r["runner_name"]) for s, r in scored[:5]]
        raise RunnerNotFoundError(
            f"No runner matched '{horse_name}' in market {market.market_id} "
            f"({market.venue} {market.start_time}). "
            f"Best candidates: {candidates}"
        )

    if len(scored) > 1:
        second_score, second_runner = scored[1]
        if (
            second_score >= RUNNER_FUZZY_THRESHOLD
            and (top_score - second_score) < RUNNER_AMBIGUITY_MARGIN
        ):
            raise AmbiguousRunnerError(
                f"Ambiguous match for '{horse_name}' in market {market.market_id}: "
                f"'{top_runner['runner_name']}' ({top_score}) vs "
                f"'{second_runner['runner_name']}' ({second_score}). "
                f"Refusing to pick."
            )

    return RunnerMatch(
        selection_id=top_runner["selection_id"],
        runner_name=top_runner["runner_name"],
        match_score=top_score,
    )
