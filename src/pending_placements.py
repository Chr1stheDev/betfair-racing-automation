"""
Pending placements: tips that can't be placed immediately because a
Betfair-side condition isn't satisfied yet (Win market not BSP-eligible,
Place market not yet open, Place market not BSP-eligible). Each entry
is retried every PLACE_RETRY_INTERVAL_SECONDS until the race goes off,
at which point the tip is skipped entirely per M4 parameter 5 (no
Win-only fallback).

Architecture mirrors src/match_watcher.py:

  handle_tip ──► try_place_tip(...)
                    │
                    ├─► all pieces ready ──► emit DecisionRecords, return
                    │
                    └─► pending_reason ──► pending_state.add(tip, reason)
                                                │
                                                ▼
                                  data/pending_placements.json
                                                │
                                                ▼
  periodic_pending_retry ──► poll_once(client, pending_state, ...)
       (background task)              │
                                      ├─► race-off passed ──► log skip, remove
                                      └─► try_place_tip(tip, ...)
                                          ├─► success ──► remove from pending
                                          │              (records emitted as
                                          │              a side effect inside
                                          │              try_place_tip)
                                          └─► still pending ──► bump attempts,
                                                                update reason

Retryable conditions (PendingReason enum):
  - WIN_MARKET_NOT_BSP_ELIGIBLE
  - PLACE_MARKET_NOT_FOUND
  - PLACE_MARKET_NOT_BSP_ELIGIBLE

Hard failures (runner not found, ambiguous runner, odds fetch error,
place ladder empty, etc.) do NOT pend. They log and the tip is skipped
outright. Retry won't recover those.

Persistence: data/pending_placements.json is rewritten on every state
mutation via atomic .tmp + replace. Sync IO; race-free under asyncio
because every read-modify-write contains no await. Identification key
is event_id (one entry per Tipstrr tip).

Remove-after-emit ordering: on a successful retry, the pending entry
is removed AFTER try_place_tip emits its DecisionRecords. If anything
crashes mid-emit, the entry stays pending and we retry next cycle.
Worst case is a rare duplicate CSV row, which the watcher dedups via
its (market_id, selection_id, placement_odds) triple and the M2 CSV
verifier accepts as multi-tipster duplicates.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, asdict
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from src.parser import Tip
from src.stake_config import StakeConfig


log = logging.getLogger("pending_placements")


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STATE_PATH = PROJECT_ROOT / "data" / "pending_placements.json"

# Tipstrr alerts use Europe/London year-round (BST in summer, GMT in winter).
# zoneinfo handles DST.
_LOCAL_TZ = ZoneInfo("Europe/London")


# ---------------------------------------------------------------------------
# Pending reason
# ---------------------------------------------------------------------------

class PendingReason(str, Enum):
    """Retryable conditions. The string value doubles as the log marker
    used in pending_skipped_at_race_off and pending_retry_still_waiting
    log lines, so daily reports can grep by reason."""
    WIN_MARKET_NOT_BSP_ELIGIBLE = "win_market_not_bsp_eligible"
    PLACE_MARKET_NOT_FOUND = "place_market_not_found"
    PLACE_MARKET_NOT_BSP_ELIGIBLE = "place_market_not_bsp_eligible"


# ---------------------------------------------------------------------------
# Tip serialization
# ---------------------------------------------------------------------------

def serialize_tip(tip: Tip) -> dict:
    """Convert a Tip to a JSON-serializable dict (race_date -> ISO)."""
    d = asdict(tip)
    d["race_date"] = tip.race_date.isoformat()
    return d


def deserialize_tip(d: dict) -> Tip:
    """Reconstruct a Tip from its serialized form."""
    d2 = dict(d)
    d2["race_date"] = date.fromisoformat(d2["race_date"])
    return Tip(**d2)


def compute_race_off_utc(tip: Tip) -> str:
    """Scheduled race-off datetime in UTC ISO format.

    Uses tip.race_date + tip.race_time interpreted in Europe/London
    (matches src/betfair_markets.py _parse_race_time). This is the
    SCHEDULED time; actual race off may drift by a few minutes but
    that's well within PLACE_RETRY_RACE_OFF_BUFFER_SECONDS.
    """
    hh, mm = tip.race_time.split(":")
    naive = datetime.combine(
        tip.race_date,
        datetime.min.time().replace(hour=int(hh), minute=int(mm)),
    )
    local = naive.replace(tzinfo=_LOCAL_TZ)
    return local.astimezone(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

@dataclass
class PendingEntry:
    """One pending tip. Mutable; last_attempt_at_utc, attempts, and
    last_reason are updated on each retry cycle."""
    event_id: str
    tip: dict           # serialized Tip (race_date as ISO str)
    race_off_utc: str   # ISO UTC; when to give up
    registered_at_utc: str
    last_attempt_at_utc: str
    attempts: int
    last_reason: str    # PendingReason.value


class PendingPlacementsState:
    """JSON-backed registry of pending tips. Same shape and contract as
    MatchWatcherState.

    All public methods are sync. File IO uses atomic .tmp + replace.
    Race-free under asyncio since every read-modify-write contains no
    await boundary.
    """

    def __init__(self, path: Path = DEFAULT_STATE_PATH) -> None:
        self._path = path
        self._entries: list[PendingEntry] = self._load()

    def _load(self) -> list[PendingEntry]:
        if not self._path.exists():
            return []
        try:
            with self._path.open("r", encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            log.error("pending_state_load_failed | path=%s | error=%s", self._path, e)
            return []
        raw = data.get("pending", [])
        return [PendingEntry(**r) for r in raw]

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        payload = {"pending": [asdict(e) for e in self._entries]}
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, sort_keys=True)
        tmp.replace(self._path)

    def add(
        self,
        event_id: str,
        tip: Tip,
        reason: PendingReason,
        when_utc: str,
    ) -> bool:
        """Register a tip for retry. Idempotent: if event_id already
        present, updates last_reason / last_attempt_at_utc / attempts
        in place and returns False. Returns True if a new entry was
        added.
        """
        for e in self._entries:
            if e.event_id == event_id:
                e.last_reason = reason.value
                e.last_attempt_at_utc = when_utc
                e.attempts += 1
                self._save()
                return False
        self._entries.append(PendingEntry(
            event_id=event_id,
            tip=serialize_tip(tip),
            race_off_utc=compute_race_off_utc(tip),
            registered_at_utc=when_utc,
            last_attempt_at_utc=when_utc,
            attempts=1,
            last_reason=reason.value,
        ))
        self._save()
        return True

    def update_attempt(
        self,
        event_id: str,
        reason: PendingReason,
        when_utc: str,
    ) -> None:
        """Bump attempts and refresh reason on an existing entry. No-op
        if the entry was already removed (e.g. by a concurrent race-off
        sweep)."""
        for e in self._entries:
            if e.event_id == event_id:
                e.last_reason = reason.value
                e.last_attempt_at_utc = when_utc
                e.attempts += 1
                self._save()
                return

    def remove(self, event_id: str) -> bool:
        """Remove an entry. Returns True if removed, False if not found."""
        before = len(self._entries)
        self._entries = [e for e in self._entries if e.event_id != event_id]
        if len(self._entries) < before:
            self._save()
            return True
        return False

    def snapshot(self) -> list[PendingEntry]:
        """Defensive copy of current entries. Safe to iterate even if
        the underlying state mutates during iteration."""
        return [PendingEntry(**asdict(e)) for e in self._entries]

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, event_id: str) -> bool:
        return any(e.event_id == event_id for e in self._entries)


# ---------------------------------------------------------------------------
# Race-off detection
# ---------------------------------------------------------------------------

def is_race_off_passed(entry: PendingEntry, buffer_seconds: int) -> bool:
    """True if the scheduled race-off time + buffer_seconds has passed.

    Buffer absorbs the gap between scheduled off and actual off (typically
    1-2 min) so we don't give up while a race is just running late.
    """
    try:
        race_off = datetime.fromisoformat(entry.race_off_utc)
    except ValueError:
        # Malformed timestamp — treat as expired so we don't spin forever.
        log.warning(
            "pending_malformed_race_off_utc | event_id=%s | value=%r",
            entry.event_id, entry.race_off_utc,
        )
        return True
    cutoff = race_off + timedelta(seconds=buffer_seconds)
    return datetime.now(timezone.utc) >= cutoff


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Polling
# ---------------------------------------------------------------------------

def poll_once(
    client,
    session,
    stake_config: StakeConfig,
    pending_state: PendingPlacementsState,
    watcher_state,
    race_off_buffer_seconds: int,
    enable_real_placement: bool = False,
    alerter=None,
) -> dict:
    """One retry iteration.

    For each pending entry:
      1. If race-off + buffer has passed: log skip, remove from state.
      2. Otherwise: call try_place_tip() with the bet-type-specific
         stake (EW vs Win) looked up from stake_config. On success
         (pending_reason is None), remove from state — records were
         emitted as a side effect. On still-pending, bump attempts
         and refresh reason.

    If stake_config.is_paused() is True, the whole iteration is skipped:
    no retries are attempted, pending entries remain in the queue, and
    race-off expiry continues to apply on subsequent unpaused ticks.

    Returns stats: {pending, retried, placed, expired, errors}.

    Lazy-imports try_place_tip and get_stake_for_tip to avoid a circular
    import between src.orchestrator and src.pending_placements at
    module-load time.
    """
    from src.orchestrator import try_place_tip
    from src.odds_gate import get_stake_for_tip

    snapshot = pending_state.snapshot()
    if not snapshot:
        return {"pending": 0, "retried": 0, "placed": 0, "expired": 0, "errors": 0}

    if stake_config.is_paused():
        log.info("pending_retry_skipped_paused | pending=%d", len(snapshot))
        return {
            "pending": len(snapshot),
            "retried": 0, "placed": 0, "expired": 0, "errors": 0,
        }

    placed = 0
    expired = 0
    retried = 0
    errors = 0

    for entry in snapshot:
        if is_race_off_passed(entry, race_off_buffer_seconds):
            log.warning(
                "pending_skipped_at_race_off | event_id=%s | reason=%s | "
                "horse=%s | race_off_utc=%s | attempts=%d",
                entry.event_id, entry.last_reason,
                entry.tip.get("horse"), entry.race_off_utc, entry.attempts,
            )
            pending_state.remove(entry.event_id)
            expired += 1
            continue

        try:
            tip = deserialize_tip(entry.tip)
        except Exception as e:
            log.exception(
                "pending_deserialize_failed | event_id=%s | error=%s",
                entry.event_id, e,
            )
            errors += 1
            continue

        try:
            stake = get_stake_for_tip(tip, stake_config)
            records, pending_reason = try_place_tip(
                tip, client, session, stake,
                event_id=entry.event_id,
                watcher_state=watcher_state,
                enable_real_placement=enable_real_placement,
                alerter=alerter,
            )
        except Exception as e:
            log.exception(
                "pending_retry_unhandled_error | event_id=%s | error=%s",
                entry.event_id, e,
            )
            errors += 1
            continue

        retried += 1

        if pending_reason is None:
            # Records emitted (or zero records on hard failure — either
            # way, we're done retrying this tip). Remove pending entry
            # AFTER the emit so a crash mid-emit means we retry next
            # cycle rather than lose the tip.
            pending_state.remove(entry.event_id)
            placed += 1
            log.info(
                "pending_placed | event_id=%s | horse=%s | attempts=%d | "
                "records=%d",
                entry.event_id, tip.horse, entry.attempts, len(records),
            )
        else:
            pending_state.update_attempt(
                entry.event_id, pending_reason, _now_utc_iso(),
            )
            log.info(
                "pending_retry_still_waiting | event_id=%s | horse=%s | "
                "reason=%s | attempts=%d",
                entry.event_id, tip.horse, pending_reason.value,
                entry.attempts + 1,
            )

    return {
        "pending": len(snapshot),
        "retried": retried,
        "placed": placed,
        "expired": expired,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# Async wrapper
# ---------------------------------------------------------------------------

async def periodic_pending_retry(
    betfair_client,
    session,
    stake_config: StakeConfig,
    pending_state: PendingPlacementsState,
    watcher_state,
    interval_seconds: int,
    race_off_buffer_seconds: int,
    enable_real_placement: bool = False,
    alerter=None,
) -> None:
    """Background task: every interval_seconds, run one poll_once.

    Same shape as periodic_match_watcher: infinite loop, per-iteration
    try/except so a single hiccup doesn't kill the loop, clean
    cancellation via asyncio.CancelledError.
    """
    log.info(
        "pending_retry_started | interval_seconds=%d | "
        "race_off_buffer_seconds=%d | initial_pending=%d",
        interval_seconds, race_off_buffer_seconds, len(pending_state),
    )
    try:
        while True:
            await asyncio.sleep(interval_seconds)
            try:
                stats = poll_once(
                    betfair_client, session, stake_config,
                    pending_state, watcher_state, race_off_buffer_seconds,
                    enable_real_placement=enable_real_placement,
                    alerter=alerter,
                )
                if (
                    stats["pending"] > 0
                    or stats["placed"] > 0
                    or stats["expired"] > 0
                ):
                    log.info(
                        "pending_retry_tick | pending=%d | retried=%d | "
                        "placed=%d | expired=%d | errors=%d | remaining=%d",
                        stats["pending"], stats["retried"], stats["placed"],
                        stats["expired"], stats["errors"], len(pending_state),
                    )
            except Exception as e:
                log.exception("pending_retry_iteration_failed | error=%s", e)
    except asyncio.CancelledError:
        log.info(
            "pending_retry_stopped | remaining_pending=%d", len(pending_state),
        )
        raise
