"""
Orchestrator: Tip -> Decision pipeline, decoupled from the message source.

The listener calls handle_tip() with a parsed Tip and an authenticated
Betfair client. The orchestrator runs market lookup, runner lookup, odds
fetch, gate evaluation, and decision logging. All errors are caught and
logged: a single bad alert must never crash the daemon.

Order type (client decision, 2026-10-11): every real bet is a pure Betfair
Starting Price (BSP) bet from the moment the tip arrives; there is no
attempt at the advised odds first (see src/betfair_placement.py). The
advised odds are still recorded in decisions.csv as placement_odds for
reference.

Placement policy (client clarification, 2026-05-06): always place at
advised odds (rounded UP to nearest valid Betfair tick) with persistence
= KEEP IN PLAY. No skip based on current Betfair odds or liquidity. Only
technical failures (market not found / runner not in market / runner
scratched) result in no CSV row for the Win leg.

Each-way (Q1/Q2 confirmation, 2026-05-08): when tip.is_each_way is True,
the Place market is also resolved (find_place_market on the same event_id
as the Win market), the Place runner located in that market, and Betfair's
current best back fetched on the Place market. Each leg gets full stake
(Q1, EW = 2x exposure). Place leg priced at round_up_to_tick(place_back),
KEEP IN PLAY (Q2). Any failure in the Place pipeline degrades the tip to
Win-only with a logged 'place_leg_skipped' warning — never crashes.

Persistent dedup (M3-1.6): catchup_recent and the live handler both
check ProcessedIdStore.is_processed before processing, and mark every
encountered msg_id in a finally so a daemon restart never re-evaluates
an already-seen message.

Structured event_id logging (M3-1.7): every log line emitted while
processing a single parsed tip carries event_id=<12-hex>. Both legs of
an each-way tip share the same event_id. Daily-report tool groups by
event_id.

Reconnect reconciliation (M3-1.8): periodic_reconcile() runs as a
background task and re-sweeps the last hour every 30 minutes. Dedup
makes it idempotent — already-processed messages are skipped. Backstop
for transient Telegram disconnects that Telethon's getDifference might
miss during a multi-day soak.

Match watcher integration (M3-2.2B): handle_tip and catchup_recent
accept an optional watcher_state. When provided, every successful
DecisionRecord is registered for retrospective classification by
src/match_watcher.py's polling task. The Win leg and any Place leg
register independently (different markets). Multi-tipster duplicates
share one watch entry and classify together. The parameter defaults
to None so test fixtures and any caller without a watcher continue
to work unchanged.

Catch-up: on startup the listener calls catchup_recent() to backfill any
alerts the bot fired while the daemon was offline. Tipstrr typically posts
the next day's tips the previous evening, so a freshly-started daemon
without catch-up would miss the entire day's tips.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from src.betfair_markets import (
    AmbiguousRunnerError,
    MarketLookupError,
    MarketMatch,
    MarketNotFoundError,
    PLACE_START_TIME_DRIFT_WARN_SECONDS,
    RunnerMatch,
    RunnerNotFoundError,
    find_market,
    find_place_market,
    find_runner,
)
from src.alerter import Alerter
from src.betfair_placement import place_real_order
from src.dedup import ProcessedIdStore
from src.match_watcher import MatchWatcherState
from src.pending_placements import PendingPlacementsState, PendingReason
from src.odds_gate import (
    DecisionRecord,
    evaluate,
    fetch_back_odds,
    get_stake_for_tip,
    log_decision,
)
from src.stake_config import StakeConfig
from src.parser import Tip, TipParseError, parse_tip


log = logging.getLogger("orchestrator")


# ---------------------------------------------------------------------------
# Event id (per-tip log grouping)
# ---------------------------------------------------------------------------

def new_event_id() -> str:
    """Short UUID-derived event identifier for log grouping.

    12 hex chars = 48 bits. Collision-free at our scale (a 7-day
    validation window has well under 1500 tips total). Daily report
    greps by event_id to assemble the complete story of one tip
    across the orchestrator's log lines.
    """
    return uuid.uuid4().hex[:12]


# ---------------------------------------------------------------------------
# Session keepalive
# ---------------------------------------------------------------------------

# Betfair AU sessions expire after ~4h of inactivity. We refresh every 3h
# defensively. The keepalive endpoint resets the timer without re-authing.
SESSION_KEEPALIVE_SECONDS = 3 * 60 * 60


class SessionKeeper:
    """
    Tracks last keepalive time. Call .maybe_refresh(client) before each
    pipeline run; refreshes only if the threshold has passed.
    """

    def __init__(self) -> None:
        self._last = time.monotonic()

    def maybe_refresh(self, client) -> None:
        now = time.monotonic()
        if now - self._last < SESSION_KEEPALIVE_SECONDS:
            return
        try:
            client.keep_alive()
            self._last = now
            log.info("session_keepalive_ok")
        except Exception as e:
            log.error("session_keepalive_failed | error=%s", e)


# ---------------------------------------------------------------------------
# Place-leg resolution (each-way only, best-effort)
# ---------------------------------------------------------------------------

def _resolve_place_leg(
    client,
    tip: Tip,
    win_market: MarketMatch,
    event_id: str,
) -> tuple[
    Optional[MarketMatch],
    Optional[RunnerMatch],
    Optional[float],
    Optional[PendingReason],
]:
    """
    Resolve (place_market, place_runner, place_betfair_odds, pending_reason)
    for an EW tip.

    Return shape:
      - (m, r, o, None)            : Place leg fully resolved.
      - (None, None, None, reason) : Retryable condition — caller registers
                                     the whole tip in the pending queue
                                     (no Win-only fallback per M4 param 5).
      - (None, None, None, None)   : Hard failure (runner not found, odds
                                     fetch error, etc.) — caller skips tip
                                     entirely, no retry.
    """
    try:
        place_market = find_place_market(client, win_market)
    except Exception as e:
        log.warning(
            "place_leg_skipped | event_id=%s | reason=place_market_lookup_failed | "
            "horse=%s | event_id_betfair=%s | error=%s",
            event_id, tip.horse, win_market.event_id, e,
        )
        return None, None, None, None

    if place_market is None:
        # Retryable: Place markets typically open closer to race time.
        log.info(
            "place_market_pending | event_id=%s | reason=place_market_not_found | "
            "horse=%s | event_id_betfair=%s",
            event_id, tip.horse, win_market.event_id,
        )
        return None, None, None, PendingReason.PLACE_MARKET_NOT_FOUND

    # Telemetry: warn if Place market's start_time drifts from Win's by
    # more than the tolerance. Non-blocking, informational only.
    drift = abs(
        (place_market.start_time - win_market.start_time).total_seconds()
    )
    if drift > PLACE_START_TIME_DRIFT_WARN_SECONDS:
        log.info(
            "place_market_start_time_drift | event_id=%s | horse=%s | "
            "win_start=%s | place_start=%s | drift_seconds=%.0f",
            event_id, tip.horse,
            win_market.start_time.isoformat(),
            place_market.start_time.isoformat(),
            drift,
        )

    if not place_market.bsp_market:
        # Retryable per M4 item 3. BSP eligibility rarely flips in practice
        # but the retry path is uniform; if still non-BSP at race off the
        # pending sweep gives up.
        log.info(
            "place_market_pending | event_id=%s | reason=place_market_not_bsp_eligible | "
            "horse=%s | place_market=%s",
            event_id, tip.horse, place_market.market_id,
        )
        return None, None, None, PendingReason.PLACE_MARKET_NOT_BSP_ELIGIBLE

    try:
        place_runner = find_runner(place_market, tip.horse)
    except (RunnerNotFoundError, AmbiguousRunnerError) as e:
        log.warning(
            "place_leg_skipped | event_id=%s | reason=place_runner_resolution_failed | "
            "horse=%s | place_market=%s | error=%s",
            event_id, tip.horse, place_market.market_id, e,
        )
        return None, None, None, None
    except Exception as e:
        log.warning(
            "place_leg_skipped | event_id=%s | reason=place_runner_lookup_unexpected | "
            "horse=%s | place_market=%s | error=%s",
            event_id, tip.horse, place_market.market_id, e,
        )
        return None, None, None, None

    try:
        place_betfair_odds = fetch_back_odds(
            client, place_market.market_id, place_runner.selection_id,
        )
    except Exception as e:
        log.warning(
            "place_leg_skipped | event_id=%s | reason=place_odds_fetch_failed | "
            "horse=%s | place_market=%s | error=%s",
            event_id, tip.horse, place_market.market_id, e,
        )
        return None, None, None, None

    if place_betfair_odds is None:
        log.warning(
            "place_leg_skipped | event_id=%s | reason=place_back_ladder_empty | "
            "horse=%s | place_market=%s",
            event_id, tip.horse, place_market.market_id,
        )
        return None, None, None, None

    return place_market, place_runner, place_betfair_odds, None


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

def try_place_tip(
    tip: Tip,
    client,
    session: SessionKeeper,
    stake: float,
    event_id: str,
    watcher_state: Optional[MatchWatcherState] = None,
    enable_real_placement: bool = False,
    alerter: Optional[Alerter] = None,
) -> tuple[list[DecisionRecord], Optional[PendingReason]]:
    """
    One synchronous placement attempt. Used both at tip arrival
    (handle_tip wraps this) and from periodic_pending_retry's
    poll_once.

    Returns:
      ([records], None)          : Tip placed successfully; DecisionRecords
                                   emitted, watcher registered (if provided).
      ([],        None)          : Hard failure (Win market missing, runner
                                   not found, odds fetch error, EW Place
                                   hard failure). Skip tip, do NOT retry.
      ([],        PendingReason) : Retryable condition. Caller registers
                                   the tip in the pending queue. NO records
                                   are emitted; nothing is placed (M4 param
                                   5: no Win-only fallback for EW tips).
    """
    # Win-only pivot (client decision, 2026-05-20): each-way is no longer handled.
    # The client pauses the EW tipsters at source; this guards any EW tip that
    # slips through, skipping it entirely rather than placing a partial
    # bet. The EW logic below (place-leg resolution, pending) stays in
    # place but unreachable — dormant for possible later revival.
    if tip.is_each_way:
        log.info(
            "each_way_skipped | event_id=%s | tipster=%s | horse=%s | "
            "reason=win_only_pivot",
            event_id, tip.tipster, tip.horse,
        )
        return [], None

    session.maybe_refresh(client)

    # ---- Win leg ----

    try:
        win_market = find_market(client, tip)
    except MarketNotFoundError as e:
        log.warning(
            "market_not_found | event_id=%s | horse=%s | each_way=%s | error=%s",
            event_id, tip.horse, tip.is_each_way, e,
        )
        return [], None
    except MarketLookupError as e:
        log.error(
            "market_lookup_error | event_id=%s | horse=%s | each_way=%s | error=%s",
            event_id, tip.horse, tip.is_each_way, e,
        )
        return [], None

    if not win_market.bsp_market:
        # Retryable per M4 item 3. Logged at info; the
        # tip_pending_registered line in handle_tip carries the warning
        # weight at registration time.
        log.info(
            "win_market_pending | event_id=%s | reason=win_market_not_bsp_eligible | "
            "horse=%s | each_way=%s | market=%s",
            event_id, tip.horse, tip.is_each_way, win_market.market_id,
        )
        return [], PendingReason.WIN_MARKET_NOT_BSP_ELIGIBLE

    try:
        win_runner = find_runner(win_market, tip.horse)
    except (RunnerNotFoundError, AmbiguousRunnerError) as e:
        log.warning(
            "runner_resolution_failed | event_id=%s | horse=%s | each_way=%s | "
            "market=%s | error=%s",
            event_id, tip.horse, tip.is_each_way, win_market.market_id, e,
        )
        return [], None

    try:
        win_betfair_odds = fetch_back_odds(
            client, win_market.market_id, win_runner.selection_id,
        )
    except Exception as e:
        log.error(
            "odds_fetch_failed | event_id=%s | horse=%s | each_way=%s | "
            "market=%s | error=%s",
            event_id, tip.horse, tip.is_each_way, win_market.market_id, e,
        )
        return [], None

    # ---- Place leg (only when tip.is_each_way) ----

    place_market: Optional[MarketMatch] = None
    place_runner: Optional[RunnerMatch] = None
    place_betfair_odds: Optional[float] = None

    if tip.is_each_way:
        (
            place_market,
            place_runner,
            place_betfair_odds,
            place_pending,
        ) = _resolve_place_leg(client, tip, win_market, event_id)
        if place_pending is not None:
            # Retryable Place-side condition. Register the WHOLE tip as
            # pending (no Win-only fallback per M4 param 5). Neither leg
            # gets placed yet; the pending sweep retries until both legs
            # resolve or the race goes off.
            return [], place_pending
        if place_market is None:
            # Place-side hard failure. Skip the tip entirely — no
            # Win-only fallback under M4.
            return [], None

    # ---- Evaluate and log ----

    records = evaluate(
        tip, win_market, win_runner, win_betfair_odds, stake,
        place_market=place_market,
        place_runner=place_runner,
        place_betfair_odds=place_betfair_odds,
    )

    # Real Betfair placement (M4 item 4b). Fires only when the daemon
    # was started with MANUAL_PLACEMENT_ENABLED=true in config/.env;
    # otherwise we never reach this branch and stay in simulation mode.
    # CSV write + watcher registration below run in both modes so the
    # audit trail stays consistent across the live and simulation paths.
    # Critical failures (insufficient funds, invalid app key) are logged
    # with CRITICAL_PLACEMENT_FAILURE — item 8 alerts will grep this.
    # Every order is a pure BSP bet; price= is advised-odds context for
    # the logs only and is not sent to Betfair.
    if enable_real_placement:
        for record in records:
            result = place_real_order(
                client,
                event_id=event_id,
                market_id=record.market_id,
                selection_id=record.selection_id,
                stake_aud=record.stake_aud,
                bet_type=record.bet_type,
                price=record.placement_odds,
            )
            if result.is_success:
                log.info(
                    "real_bet_placed | event_id=%s | bet_type=%s | "
                    "bet_id=%s | market_id=%s | selection_id=%s | "
                    "stake_aud=%.2f",
                    event_id, record.bet_type, result.bet_id,
                    record.market_id, record.selection_id, record.stake_aud,
                )
            elif result.is_critical:
                log.error(
                    "CRITICAL_PLACEMENT_FAILURE | event_id=%s | bet_type=%s | "
                    "market_id=%s | error_code=%s | error_msg=%s",
                    event_id, record.bet_type, record.market_id,
                    result.error_code, result.error_msg,
                )
                if alerter is not None:
                    alerter.notify(
                        category="placement_critical",
                        text=(
                            "CRITICAL placement failure\n\n"
                            f"Event: {event_id}\n"
                            f"Tipster: {tip.tipster}\n"
                            f"Horse: {tip.horse}\n"
                            f"Race: {tip.race_date} {tip.race_time} "
                            f"{tip.track}\n"
                            f"Bet type: {record.bet_type}\n"
                            f"Market: {record.market_id}\n"
                            f"Error: {result.error_code}\n"
                            f"Details: {result.error_msg}\n\n"
                            "Daemon continues running; use /pause to halt."
                        ),
                    )
            else:
                log.warning(
                    "real_bet_failed | event_id=%s | bet_type=%s | "
                    "market_id=%s | error_code=%s | terminal=%s | "
                    "error_msg=%s",
                    event_id, record.bet_type, record.market_id,
                    result.error_code, result.is_terminal, result.error_msg,
                )

    for record in records:
        log_decision(record)
        # 'decision | tipster=' preserved verbatim so the verifier's
        # decision-line cross-check matches.
        log.info(
            "decision | tipster=%s | event_id=%s | horse=%s | bet_type=%s | "
            "advised=%.2f | placement=%.2f | betfair_back=%s | "
            "persistence=%s | decision=%s",
            record.tipster,
            event_id,
            record.horse,
            record.bet_type,
            record.advised_odds,
            record.placement_odds,
            f"{record.betfair_back_odds:.2f}" if record.betfair_back_odds is not None else "None",
            record.persistence,
            record.decision,
        )
        if watcher_state is not None:
            new_entry = watcher_state.add(
                market_id=record.market_id,
                selection_id=record.selection_id,
                placement_odds=record.placement_odds,
                when_utc=record.timestamp_utc,
            )
            log.info(
                "watcher_registered | event_id=%s | bet_type=%s | "
                "market_id=%s | selection_id=%s | placement_odds=%.2f | "
                "new_entry=%s",
                event_id, record.bet_type, record.market_id,
                record.selection_id, record.placement_odds, new_entry,
            )

    return records, None


def handle_tip(
    tip: Tip,
    client,
    session: SessionKeeper,
    stake: float,
    event_id: str = "",
    watcher_state: Optional[MatchWatcherState] = None,
    pending_state: Optional[PendingPlacementsState] = None,
    enable_real_placement: bool = False,
    alerter: Optional[Alerter] = None,
) -> list[DecisionRecord]:
    """
    Run the full pipeline for one Tip.

    Returns:
      - []                     when the tip is registered as pending
                               (retryable condition + pending_state provided)
                               or fails hard (no retry).
      - [win_record]           on straight Win-only success.
      - [win_record, place_rec] on full each-way placement.

    Under M4 param 5 there is no Win-only fallback: an EW tip with a
    Place-side retryable condition registers as pending, with neither
    leg placed, and the pending sweep retries every PLACE_RETRY_INTERVAL_SECONDS
    until both legs resolve or the race goes off.

    pending_state: when provided, retryable conditions (Win not BSP, Place
    not found, Place not BSP) register the tip for retry. When None
    (tests, or callers without the pending sweep wired), retryable
    conditions log and result in [] just like hard failures.

    Errors are logged but never raised — the listener must keep running.
    """
    if not event_id:
        event_id = new_event_id()

    records, pending_reason = try_place_tip(
        tip, client, session, stake,
        event_id=event_id,
        watcher_state=watcher_state,
        enable_real_placement=enable_real_placement,
        alerter=alerter,
    )

    if pending_reason is not None:
        if pending_state is not None:
            new_entry = pending_state.add(
                event_id=event_id,
                tip=tip,
                reason=pending_reason,
                when_utc=datetime.now(timezone.utc).isoformat(),
            )
            log.info(
                "tip_pending_registered | event_id=%s | horse=%s | reason=%s | "
                "new_entry=%s | pending_count=%d",
                event_id, tip.horse, pending_reason.value, new_entry,
                len(pending_state),
            )
        else:
            log.info(
                "tip_pending_no_state | event_id=%s | horse=%s | reason=%s",
                event_id, tip.horse, pending_reason.value,
            )

    return records


# ---------------------------------------------------------------------------
# Catch-up
# ---------------------------------------------------------------------------

async def catchup_recent(
    telegram_client,
    chat_id: int,
    betfair_client,
    session: SessionKeeper,
    stake_config: StakeConfig,
    lookback_minutes: int,
    dedup_store: ProcessedIdStore,
    watcher_state: Optional[MatchWatcherState] = None,
    pending_state: Optional[PendingPlacementsState] = None,
    enable_real_placement: bool = False,
    alerter: Optional[Alerter] = None,
) -> None:
    """
    Pull recent messages from the Tipstrr bot chat and run the pipeline
    on each parseable, not-yet-processed tip. Used both at daemon startup
    (24h lookback) and from periodic_reconcile (60min lookback).

    watcher_state, if provided, is threaded through to handle_tip so
    catchup-processed tips also register for retrospective classification.
    """
    if lookback_minutes <= 0:
        log.info("catchup_disabled | lookback_minutes=%d", lookback_minutes)
        return

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=lookback_minutes)
    log.info(
        "catchup_start | lookback_minutes=%d | cutoff=%s | already_processed=%d",
        lookback_minutes, cutoff.isoformat(), len(dedup_store),
    )

    messages_seen = 0
    tips_parsed = 0
    decisions_made = 0
    parse_failures = 0
    dedup_skips = 0

    async for msg in telegram_client.iter_messages(chat_id):
        if msg.date < cutoff:
            break

        messages_seen += 1

        if dedup_store.is_processed(msg.id):
            dedup_skips += 1
            continue

        try:
            raw = msg.raw_text or ""

            if not raw.lstrip().startswith("NEW TIP ALERT"):
                continue

            try:
                tip = parse_tip(raw)
            except TipParseError as e:
                parse_failures += 1
                log.error("catchup_parse_failed | msg_id=%s | error=%s", msg.id, e)
                continue

            tips_parsed += 1
            event_id = new_event_id()
            log.info(
                "catchup_tip | event_id=%s | msg_id=%s | tipster=%s | date=%s | "
                "time=%s | track=%s | horse=%s | each_way=%s | advised_odds=%.2f",
                event_id, msg.id, tip.tipster, tip.race_date.isoformat(),
                tip.race_time, tip.track, tip.horse, tip.is_each_way,
                tip.advised_odds,
            )

            if stake_config.is_paused():
                log.info(
                    "catchup_tip_skipped_paused | event_id=%s | msg_id=%s | "
                    "horse=%s",
                    event_id, msg.id, tip.horse,
                )
                continue

            try:
                stake = get_stake_for_tip(tip, stake_config)
                records = handle_tip(
                    tip, betfair_client, session, stake,
                    event_id=event_id,
                    watcher_state=watcher_state,
                    pending_state=pending_state,
                    enable_real_placement=enable_real_placement,
                    alerter=alerter,
                )
                decisions_made += len(records)
            except Exception as e:
                log.exception(
                    "catchup_unhandled_error | event_id=%s | msg_id=%s | error=%s",
                    event_id, msg.id, e,
                )
        finally:
            dedup_store.mark(msg.id)

    log.info(
        "catchup_done | messages_seen=%d | tips_parsed=%d | "
        "decisions_made=%d | parse_failures=%d | dedup_skips=%d",
        messages_seen, tips_parsed, decisions_made, parse_failures, dedup_skips,
    )


# ---------------------------------------------------------------------------
# Periodic reconcile (background backstop)
# ---------------------------------------------------------------------------

async def periodic_reconcile(
    telegram_client,
    chat_id: int,
    betfair_client,
    session: SessionKeeper,
    stake_config: StakeConfig,
    dedup_store: ProcessedIdStore,
    interval_seconds: int,
    lookback_minutes: int,
    watcher_state: Optional[MatchWatcherState] = None,
    pending_state: Optional[PendingPlacementsState] = None,
    enable_real_placement: bool = False,
    alerter: Optional[Alerter] = None,
) -> None:
    """
    Background task: every `interval_seconds`, run catchup_recent over
    the last `lookback_minutes` of Tipstrr-bot messages. Dedup makes the
    sweep idempotent — already-processed msg_ids are skipped, only new
    ones reach handle_tip.

    Why: Telethon auto-reconnects on transient network blips and uses
    getDifference to fetch missed updates, but during a multi-day soak
    we'd rather not bet correctness on that internal behavior. This
    background sweep is a belt-and-suspenders backstop against any
    class of disconnect Telethon doesn't surface to the live event
    handler.

    watcher_state is threaded through so reconciled tips also register
    for retrospective classification.

    Concurrency: handle_tip is fully synchronous, so the
    is_processed -> mark window has no await boundary. Two concurrent
    tasks (live handler and this reconcile) cannot interleave inside
    that window under asyncio's cooperative scheduling. dedup_store
    operations are therefore race-free without explicit locking.

    Cancellation-safe: cancellation during await asyncio.sleep raises
    CancelledError which is logged once and re-raised so the parent
    can await us cleanly.
    """
    log.info(
        "periodic_reconcile_started | interval_seconds=%d | lookback_minutes=%d",
        interval_seconds, lookback_minutes,
    )
    try:
        while True:
            await asyncio.sleep(interval_seconds)
            log.info("periodic_reconcile_tick")
            try:
                await catchup_recent(
                    telegram_client=telegram_client,
                    chat_id=chat_id,
                    betfair_client=betfair_client,
                    session=session,
                    stake_config=stake_config,
                    lookback_minutes=lookback_minutes,
                    dedup_store=dedup_store,
                    watcher_state=watcher_state,
                    pending_state=pending_state,
                    enable_real_placement=enable_real_placement,
                    alerter=alerter,
                )
            except Exception as e:
                log.exception(
                    "periodic_reconcile_iteration_failed | error=%s", e,
                )
    except asyncio.CancelledError:
        log.info("periodic_reconcile_stopped")
        raise
