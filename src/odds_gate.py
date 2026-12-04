"""
Odds gate / placement record builder.

Spec (client clarification, 2026-05-06, plus Q1/Q2 confirmations 2026-05-08):
- Always place at advised odds with persistence = MARKET ON CLOSE (Win leg).
- Do not skip based on current Betfair odds or current liquidity.
- Advised odds are rounded UP to the nearest valid Betfair price tick.
- Current Betfair best back is recorded for reference (Win leg).
- Stake is fixed and configurable via STAKE_AUD_PER_TIP.
- Bookmaker hint in alerts is ignored — always Betfair.

Each-way handling (Q1/Q2, 2026-05-08):
- Each-way tips produce two placement records: a Win leg + a Place leg.
- M4 param 1 (2026-05-15): total stake auto-split 50/50 across legs
  ($12.50 each on a $25 EW). EW commits 1x exposure total, not 2x.
- Q2: the Place leg is priced at the current Betfair best back on the
  Place market, rounded UP to tick, MARKET ON CLOSE.
- The Place row's advised_odds column carries tip.advised_odds (the
  Win-side advised) so the two legs of an EW tip can be joined back to
  the source by (tipster, race, horse).
- Each-way tips degrade to a single Win-leg record (bet_type=EACH_WAY_WIN_LEG)
  if any of place_market / place_runner / place_betfair_odds is missing.

Match classification (M3-2.x):
- DecisionRecord gains match_status and classified_at_utc fields. They
  default to empty strings at decision time and are updated later by
  the match watcher (src/match_watcher.py) once the race settles.
- match_status is one of "" (unclassified), MATCHED_PREPLAY,
  MATCHED_IN_PLAY, NEVER_MATCHED. See src/match_classifier.py.

Outputs:
- list[DecisionRecord] per evaluation (length 1 or 2)
- One CSV row per record in data/decisions.csv (19 columns post-M4-6)
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from decimal import Decimal, ROUND_UP
from pathlib import Path
from typing import Optional

from src.betfair_markets import MarketMatch, RunnerMatch
from src.parser import Tip


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DECISIONS_CSV = PROJECT_ROOT / "data" / "decisions.csv"

DECISION_FIELDS = [
    "timestamp_utc",
    "tipster",
    "race_date",
    "race_time",
    "track",
    "horse",
    "bet_type",            # WIN | EACH_WAY_WIN_LEG | EACH_WAY_PLACE_LEG
    "advised_odds",
    "placement_odds",
    "betfair_back_odds",
    "stake_aud",
    "stake_currency",
    "market_id",
    "selection_id",
    "persistence",
    "decision",
    "reason",
    "match_status",        # "" | MATCHED_PREPLAY | MATCHED_IN_PLAY | NEVER_MATCHED
    "classified_at_utc",   # ISO timestamp when classification finished, or ""
]

PERSISTENCE_MARKET_ON_CLOSE = "MARKET_ON_CLOSE"

BET_TYPE_WIN = "WIN"
BET_TYPE_EACH_WAY_WIN_LEG = "EACH_WAY_WIN_LEG"
BET_TYPE_EACH_WAY_PLACE_LEG = "EACH_WAY_PLACE_LEG"


# ---------------------------------------------------------------------------
# Betfair price tick rounding
# ---------------------------------------------------------------------------

# Range -> (upper_bound_exclusive, increment)
_TICK_TABLE = [
    (Decimal("2"), Decimal("0.01")),    # 1.01-2.00
    (Decimal("3"), Decimal("0.02")),    # 2.00-3.00
    (Decimal("4"), Decimal("0.05")),    # 3.00-4.00
    (Decimal("6"), Decimal("0.10")),    # 4.00-6.00
    (Decimal("10"), Decimal("0.20")),   # 6.00-10.00
    (Decimal("20"), Decimal("0.50")),   # 10.00-20.00
    (Decimal("30"), Decimal("1")),      # 20.00-30.00
    (Decimal("50"), Decimal("2")),      # 30.00-50.00
    (Decimal("100"), Decimal("5")),     # 50.00-100.00
    (Decimal("1000"), Decimal("10")),   # 100.00-1000.00
]

_MIN_PRICE = Decimal("1.01")
_MAX_PRICE = Decimal("1000")


def round_up_to_tick(price: float) -> float:
    """Round `price` UP to the nearest valid Betfair Exchange tick."""
    p = Decimal(str(price))
    if p <= _MIN_PRICE:
        return float(_MIN_PRICE)
    if p >= _MAX_PRICE:
        return float(_MAX_PRICE)

    for upper_bound, inc in _TICK_TABLE:
        if p < upper_bound:
            quotient = (p / inc).to_integral_value(rounding=ROUND_UP)
            return float(quotient * inc)
    return float(p)


# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DecisionRecord:
    """
    One placement decision, ready to log.

    advised_odds:        What the tipster said (raw, may not be a Betfair tick).
                         On EACH_WAY_PLACE_LEG rows this carries tip.advised_odds
                         (Win-side) for audit traceability.
    placement_odds:      The price the bet would be placed at on Betfair.
                         Win leg: round_up_to_tick(advised_odds).
                         Place leg: round_up_to_tick(betfair_back_odds).
    betfair_back_odds:   Current best back on Betfair at evaluation time.
                         None if the back ladder is empty.
    bet_type:            WIN | EACH_WAY_WIN_LEG | EACH_WAY_PLACE_LEG.
    persistence:         Always MARKET_ON_CLOSE per the client's spec.
    decision:            Always 'PLACE' (technical failures don't reach this point).
    match_status:        Filled in later by the match watcher (M3-2.x). Default
                         "" at decision time. Values: MATCHED_PREPLAY,
                         MATCHED_IN_PLAY, NEVER_MATCHED, or "".
    classified_at_utc:   ISO timestamp when classification finished, or "".
    """
    timestamp_utc: str
    tipster: str
    race_date: str
    race_time: str
    track: str
    horse: str
    advised_odds: float
    placement_odds: float
    betfair_back_odds: Optional[float]
    stake_aud: float
    market_id: str
    selection_id: int
    persistence: str
    decision: str
    reason: str
    bet_type: str = BET_TYPE_WIN
    stake_currency: str = "AUD"      # M4 item 6: ISO 4217 currency code.
    match_status: str = ""           # Filled later by the match watcher.
    classified_at_utc: str = ""      # ISO timestamp when classification finished.


# ---------------------------------------------------------------------------
# Betfair odds fetch
# ---------------------------------------------------------------------------

def fetch_back_odds(client, market_id: str, selection_id: int) -> Optional[float]:
    """
    Return the best available back price for `selection_id` in `market_id`,
    or None if the back ladder is empty.

    Used twice per each-way tip: once for the Win market (reference only)
    and once for the Place market (drives Place leg placement_odds).
    """
    from betfairlightweight.filters import price_projection

    books = client.betting.list_market_book(
        market_ids=[market_id],
        price_projection=price_projection(price_data=["EX_BEST_OFFERS"]),
    )
    if not books:
        return None

    for runner in books[0].runners:
        if runner.selection_id != selection_id:
            continue
        ladder = runner.ex.available_to_back
        if not ladder:
            return None
        return float(ladder[0].price)

    return None


# ---------------------------------------------------------------------------
# Decision (always PLACE, returns 1 or 2 records)
# ---------------------------------------------------------------------------

def evaluate(
    tip: Tip,
    win_market: MarketMatch,
    win_runner: RunnerMatch,
    win_betfair_odds: Optional[float],
    stake_aud: float,
    *,
    place_market: Optional[MarketMatch] = None,
    place_runner: Optional[RunnerMatch] = None,
    place_betfair_odds: Optional[float] = None,
) -> list[DecisionRecord]:
    """
    Build placement records for a tip. Always returns at least one record.

    Straight Win (tip.is_each_way is False):
        Returns [win_record] with bet_type=WIN. Place args ignored.

    Each-way (tip.is_each_way is True):
        - Full Place context provided: returns [win_record, place_record].
        - Any Place input missing: returns [win_record] only with
          bet_type=EACH_WAY_WIN_LEG. Caller logs the reason.

    match_status and classified_at_utc default to "" — filled in later by
    the match watcher once the race settles.
    """
    timestamp = datetime.now(timezone.utc).isoformat()
    records: list[DecisionRecord] = []

    # M4 param 1: each-way tips split total stake 50/50 across legs.
    # M4 param 2: Win-only tips place full stake on the Win leg. The Win
    # leg of an EW tip always gets stake/2 even if the Place leg fails
    # to resolve (item 3 will eliminate Win-only degradation entirely;
    # until then this preserves param 1's promise).
    leg_stake = stake_aud / 2 if tip.is_each_way else stake_aud

    # ---- Win leg ----

    win_placement_odds = round_up_to_tick(tip.advised_odds)
    win_bet_type = (
        BET_TYPE_EACH_WAY_WIN_LEG if tip.is_each_way else BET_TYPE_WIN
    )

    if win_betfair_odds is None:
        win_reason = (
            f"place at {win_placement_odds:.2f} "
            f"(advised {tip.advised_odds:.2f}, no current liquidity — "
            f"MARKET ON CLOSE)"
        )
    else:
        win_reason = (
            f"place at {win_placement_odds:.2f} "
            f"(advised {tip.advised_odds:.2f}, "
            f"betfair best back {win_betfair_odds:.2f}) — MARKET ON CLOSE"
        )

    records.append(DecisionRecord(
        timestamp_utc=timestamp,
        tipster=tip.tipster,
        race_date=tip.race_date.isoformat(),
        race_time=tip.race_time,
        track=tip.track,
        horse=tip.horse,
        advised_odds=tip.advised_odds,
        placement_odds=win_placement_odds,
        betfair_back_odds=win_betfair_odds,
        stake_aud=leg_stake,
        stake_currency="AUD",
        market_id=win_market.market_id,
        selection_id=win_runner.selection_id,
        persistence=PERSISTENCE_MARKET_ON_CLOSE,
        decision="PLACE",
        reason=win_reason,
        bet_type=win_bet_type,
    ))

    # ---- Place leg (only if EW with full Place context) ----

    if not tip.is_each_way:
        return records

    if place_market is None or place_runner is None or place_betfair_odds is None:
        return records

    place_placement_odds = round_up_to_tick(place_betfair_odds)
    place_reason = (
        f"each-way place leg, place at {place_placement_odds:.2f} "
        f"(betfair place market best back {place_betfair_odds:.2f}, "
        f"win-side advised was {tip.advised_odds:.2f}) — MARKET ON CLOSE"
    )

    records.append(DecisionRecord(
        timestamp_utc=timestamp,
        tipster=tip.tipster,
        race_date=tip.race_date.isoformat(),
        race_time=tip.race_time,
        track=tip.track,
        horse=tip.horse,
        advised_odds=tip.advised_odds,
        placement_odds=place_placement_odds,
        betfair_back_odds=place_betfair_odds,
        stake_aud=leg_stake,
        stake_currency="AUD",
        market_id=place_market.market_id,
        selection_id=place_runner.selection_id,
        persistence=PERSISTENCE_MARKET_ON_CLOSE,
        decision="PLACE",
        reason=place_reason,
        bet_type=BET_TYPE_EACH_WAY_PLACE_LEG,
    ))

    return records


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def log_decision(record: DecisionRecord, csv_path: Path = DECISIONS_CSV) -> None:
    """Append a decision row to the CSV, creating header on first write."""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not csv_path.exists()

    with csv_path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=DECISION_FIELDS)
        if write_header:
            writer.writeheader()
        writer.writerow(asdict(record))


# ---------------------------------------------------------------------------
# Config loader
# ---------------------------------------------------------------------------

def get_stake_for_tip(tip: Tip, stake_config) -> float:
    """Return the per-tip stake in AUD, picked by bet type.

    For each-way tips returns stake_config.get_stake_ew() (split 50/50
    across legs inside evaluate()). For Win-only tips returns
    stake_config.get_stake_win() (full stake on Win leg).

    M4 item 5 replaces the previous env-var-based get_stake(): stakes
    are now live-editable via the admin bot writing to config/stake.json,
    so the daemon picks up new values within seconds without restart.
    """
    return (
        stake_config.get_stake_ew()
        if tip.is_each_way
        else stake_config.get_stake_win()
    )
