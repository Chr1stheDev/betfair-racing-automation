"""
Match watcher: tracks in-flight bets, polls Betfair for max-back prices
in preplay vs in-play, and classifies each bet once its market settles.

Architecture:

  handle_tip ──────────► MatchWatcherState.add(market_id, selection_id,
                                               placement_odds)
                                       │
                                       ▼
                              data/classifier_state.json
                                       │
                                       ▼
  periodic_match_watcher ──► poll_once(client, state, csv_path)
       (background task)              │
                                      ├─► list_market_book(market_ids)
                                      ├─► update max_back_preplay /
                                      │   max_back_in_play in state
                                      └─► on CLOSED or max-watch-hours
                                          ─► classify_match(...)
                                          ─► update_csv_classification(...)
                                          ─► state.remove(...)

Watch key is the triple (market_id, selection_id, placement_odds). This
handles multi-tipster duplicates (N CSV rows for the same triple share
one watch entry and classify together). Each-way bets register two
separate entries because the Win and Place legs have different
market_ids.

Persistence: data/classifier_state.json is rewritten on every state
mutation via atomic .tmp + replace. Sync IO; race-free under asyncio
because the read-modify-write contains no await boundaries.

CSV write-back is also atomic: decisions.csv is rebuilt to a .tmp file
then renamed in place. Already-classified rows are skipped, so
re-classification after a daemon restart is idempotent.
"""

from __future__ import annotations

import asyncio
import csv
import json
import logging
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from src.match_classifier import (
    NEVER_MATCHED,
    classify_match,
)
from src.odds_gate import DECISION_FIELDS, DECISIONS_CSV


log = logging.getLogger("match_watcher")


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STATE_PATH = PROJECT_ROOT / "data" / "classifier_state.json"

# Betfair market status that means the race is over. We classify here.
TERMINAL_STATUSES = {"CLOSED"}

# Float-equality tolerance for placement_odds comparisons.
_PRICE_EPS = 1e-6


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

@dataclass
class WatchEntry:
    """One in-flight bet being tracked. Mutable; max_back fields update
    each poll cycle."""
    market_id: str
    selection_id: int
    placement_odds: float
    max_back_preplay: float
    max_back_in_play: float
    first_polled_at: str
    last_polled_at: str

    def matches(self, market_id: str, selection_id: int, placement_odds: float) -> bool:
        return (
            self.market_id == market_id
            and self.selection_id == selection_id
            and abs(self.placement_odds - placement_odds) < _PRICE_EPS
        )


class MatchWatcherState:
    """JSON-backed registry of in-flight bets.

    All public methods are sync. File IO uses atomic .tmp + replace so a
    crash mid-write never leaves a corrupt JSON file. Race-free under
    asyncio because every method's read-modify-write contains no await.

    The state file lives at `path` (default data/classifier_state.json,
    gitignored).
    """

    def __init__(self, path: Path = DEFAULT_STATE_PATH) -> None:
        self._path = path
        self._entries: list[WatchEntry] = self._load()

    def _load(self) -> list[WatchEntry]:
        if not self._path.exists():
            return []
        try:
            with self._path.open("r", encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            log.error("watcher_state_load_failed | path=%s | error=%s", self._path, e)
            return []
        raw_entries = data.get("watching", [])
        return [WatchEntry(**raw) for raw in raw_entries]

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        payload = {"watching": [asdict(e) for e in self._entries]}
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, sort_keys=True)
        tmp.replace(self._path)

    def add(
        self,
        market_id: str,
        selection_id: int,
        placement_odds: float,
        when_utc: str,
    ) -> bool:
        """Register a new bet to watch. Idempotent: returns False if the
        triple is already being watched, True if a new entry was added."""
        for e in self._entries:
            if e.matches(market_id, selection_id, placement_odds):
                return False
        self._entries.append(WatchEntry(
            market_id=market_id,
            selection_id=selection_id,
            placement_odds=placement_odds,
            max_back_preplay=0.0,
            max_back_in_play=0.0,
            first_polled_at=when_utc,
            last_polled_at="",
        ))
        self._save()
        return True

    def update(
        self,
        market_id: str,
        selection_id: int,
        placement_odds: float,
        observed_back: float,
        in_play: bool,
        polled_at_utc: str,
    ) -> None:
        """Bump max_back_preplay or max_back_in_play (whichever phase
        applies) with the observed best-back price. No-op if the entry
        is no longer being watched (already classified)."""
        for e in self._entries:
            if not e.matches(market_id, selection_id, placement_odds):
                continue
            if in_play:
                e.max_back_in_play = max(e.max_back_in_play, observed_back)
            else:
                e.max_back_preplay = max(e.max_back_preplay, observed_back)
            e.last_polled_at = polled_at_utc
            self._save()
            return

    def remove(
        self,
        market_id: str,
        selection_id: int,
        placement_odds: float,
    ) -> bool:
        """Remove an entry. Returns True if removed, False if not found."""
        before = len(self._entries)
        self._entries = [
            e for e in self._entries
            if not e.matches(market_id, selection_id, placement_odds)
        ]
        if len(self._entries) < before:
            self._save()
            return True
        return False

    def snapshot(self) -> list[WatchEntry]:
        """Return a defensive copy of current entries. Safe to iterate
        even if the underlying state mutates during the iteration."""
        return [
            WatchEntry(**asdict(e)) for e in self._entries
        ]

    def __len__(self) -> int:
        return len(self._entries)


# ---------------------------------------------------------------------------
# CSV write-back
# ---------------------------------------------------------------------------

def update_csv_classification(
    market_id: str,
    selection_id: int,
    placement_odds: float,
    match_status: str,
    classified_at_utc: str,
    csv_path: Path = DECISIONS_CSV,
) -> int:
    """
    Update every row in decisions.csv that matches the triple
    (market_id, selection_id, placement_odds) and is not yet classified.

    Atomic: rebuilds the file at .csv.tmp then renames in place. Returns
    the number of rows updated. Idempotent: rows whose match_status is
    already non-empty are left alone.
    """
    if not csv_path.exists():
        return 0

    with csv_path.open("r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        return 0

    updated = 0
    for row in rows:
        if row.get("match_status"):
            continue
        if row["market_id"] != market_id:
            continue
        try:
            row_selection = int(row["selection_id"])
        except (TypeError, ValueError):
            continue
        if row_selection != selection_id:
            continue
        try:
            row_placement = float(row["placement_odds"])
        except (TypeError, ValueError):
            continue
        if abs(row_placement - placement_odds) > _PRICE_EPS:
            continue
        row["match_status"] = match_status
        row["classified_at_utc"] = classified_at_utc
        updated += 1

    if updated == 0:
        return 0

    tmp = csv_path.with_suffix(csv_path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=DECISION_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(csv_path)

    return updated


# ---------------------------------------------------------------------------
# Polling
# ---------------------------------------------------------------------------

def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _watch_age_hours(first_polled_at: str) -> float:
    """How long have we been watching this entry, in hours."""
    try:
        first = datetime.fromisoformat(first_polled_at)
    except ValueError:
        return 0.0
    return (datetime.now(timezone.utc) - first).total_seconds() / 3600.0


def poll_once(
    client,
    state: MatchWatcherState,
    csv_path: Path,
    max_watch_hours: float,
) -> dict:
    """
    One polling iteration.

    For every watched entry: fetch its market book in a single batched
    list_market_book call, update max_back_preplay or max_back_in_play
    based on the in_play flag, and if the market is CLOSED (or watch age
    exceeded max_watch_hours), classify and write back to CSV.

    Returns a stats dict: {watched, polled, classified, errors}.

    Single Betfair API call per cycle regardless of how many bets are
    in flight, so cost stays flat as the watch list grows.
    """
    snapshot = state.snapshot()
    if not snapshot:
        return {"watched": 0, "polled": 0, "classified": 0, "errors": 0}

    # Refresh the Betfair session before polling. The watcher runs even
    # during long quiet periods (no Tipstrr posts), so without this the
    # session expires after ~4h and every subsequent list_market_book
    # call fails with INVALID_SESSION_INFORMATION until daemon restart.
    # keep_alive is idempotent and cheap; safe to call every poll.
    try:
        client.keep_alive()
    except Exception as e:
        log.warning("watcher_keep_alive_failed | error=%s", e)

    market_ids = sorted({e.market_id for e in snapshot})

    try:
        from betfairlightweight.filters import price_projection
        books = client.betting.list_market_book(
            market_ids=market_ids,
            price_projection=price_projection(price_data=["EX_BEST_OFFERS"]),
        )
    except Exception as e:
        log.warning(
            "watcher_poll_failed | market_count=%d | error=%s | repr=%s",
            len(market_ids), e, repr(e),
        )
        return {"watched": len(snapshot), "polled": 0, "classified": 0, "errors": 1}

    books_by_id = {b.market_id: b for b in books}
    now = _now_utc_iso()
    classified = 0

    for entry in snapshot:
        book = books_by_id.get(entry.market_id)
        if book is None:
            log.warning(
                "watcher_market_not_in_book | market_id=%s | selection_id=%s",
                entry.market_id, entry.selection_id,
            )
            continue

        runner = next(
            (r for r in book.runners if r.selection_id == entry.selection_id),
            None,
        )

        observed_back = 0.0
        if runner is not None and runner.ex is not None:
            ladder = runner.ex.available_to_back
            if ladder:
                observed_back = float(ladder[0].price)

        in_play = bool(getattr(book, "in_play", False))
        if observed_back > 0.0:
            state.update(
                entry.market_id, entry.selection_id, entry.placement_odds,
                observed_back, in_play, now,
            )

        # Refresh from state so we see this iteration's update too.
        refreshed = next(
            (e for e in state.snapshot()
             if e.matches(entry.market_id, entry.selection_id, entry.placement_odds)),
            None,
        )
        if refreshed is None:
            continue

        is_closed = book.status in TERMINAL_STATUSES
        watch_age = _watch_age_hours(refreshed.first_polled_at)
        is_timeout = watch_age >= max_watch_hours

        if not (is_closed or is_timeout):
            continue

        outcome = classify_match(
            refreshed.placement_odds,
            refreshed.max_back_preplay,
            refreshed.max_back_in_play,
        )

        n_rows = update_csv_classification(
            market_id=refreshed.market_id,
            selection_id=refreshed.selection_id,
            placement_odds=refreshed.placement_odds,
            match_status=outcome,
            classified_at_utc=now,
            csv_path=csv_path,
        )

        state.remove(refreshed.market_id, refreshed.selection_id, refreshed.placement_odds)

        log.info(
            "watcher_classified | market_id=%s | selection_id=%s | "
            "placement_odds=%.2f | outcome=%s | max_back_preplay=%.2f | "
            "max_back_in_play=%.2f | watch_age_hours=%.2f | "
            "trigger=%s | csv_rows_updated=%d",
            refreshed.market_id, refreshed.selection_id, refreshed.placement_odds,
            outcome, refreshed.max_back_preplay, refreshed.max_back_in_play,
            watch_age,
            "closed" if is_closed else "timeout",
            n_rows,
        )
        classified += 1

    return {
        "watched": len(snapshot),
        "polled": len(books),
        "classified": classified,
        "errors": 0,
    }


# ---------------------------------------------------------------------------
# Async wrapper
# ---------------------------------------------------------------------------

async def periodic_match_watcher(
    betfair_client,
    state: MatchWatcherState,
    csv_path: Path,
    interval_seconds: int,
    max_watch_hours: float,
) -> None:
    """
    Background task: every interval_seconds, run one poll_once iteration.

    Same shape as periodic_reconcile (M3-1.8): infinite loop, per-iteration
    try/except so a single Betfair hiccup doesn't kill the loop, clean
    cancellation via asyncio.CancelledError.
    """
    log.info(
        "match_watcher_started | interval_seconds=%d | "
        "max_watch_hours=%.1f | initial_watching=%d",
        interval_seconds, max_watch_hours, len(state),
    )
    try:
        while True:
            await asyncio.sleep(interval_seconds)
            try:
                stats = poll_once(
                    betfair_client, state, csv_path, max_watch_hours,
                )
                if stats["watched"] > 0 or stats["classified"] > 0:
                    log.info(
                        "match_watcher_tick | watched=%d | polled=%d | "
                        "classified=%d | errors=%d | remaining=%d",
                        stats["watched"], stats["polled"],
                        stats["classified"], stats["errors"], len(state),
                    )
            except Exception as e:
                log.exception("match_watcher_iteration_failed | error=%s", e)
    except asyncio.CancelledError:
        log.info("match_watcher_stopped | remaining_watching=%d", len(state))
        raise
