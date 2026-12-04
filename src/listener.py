"""Phase 2: listen to Tipstrr's bot only, parse each alert, run the
Betfair simulation pipeline, log everything.

On startup we run a catch-up sweep over recent chat history to recover
any alerts the bot fired while the daemon was offline. Two background
tasks then run alongside the live event handler:

  - periodic_reconcile (M3-1.8): re-sweeps the last hour every 30 min
    as a backstop for transient Telegram disconnects.
  - periodic_match_watcher (M3-2.2): polls watched markets every 30s,
    classifies bets pre-race vs in-play once their markets settle,
    writes match_status back to decisions.csv.

Persistent dedup (M3-1.6): a ProcessedIdStore is loaded at startup and
consulted before every pipeline call (live, catchup, periodic).

Structured event_id logging (M3-1.7): each parsed tip is assigned a
fresh event_id (12 hex chars) which is emitted in tip_parsed and
threaded through handle_tip's downstream log lines.

Match watcher (M3-2.2B): a MatchWatcherState is loaded at startup
(restoring any in-flight bets from a previous daemon run) and threaded
through every pipeline path. handle_tip registers each successful
DecisionRecord for retrospective classification. Configurable via
WATCHER_POLL_INTERVAL_SECONDS (default 30) and WATCHER_MAX_WATCH_HOURS
(default 6.0).

Filters incoming messages to the Tipstrr bot's chat_id. Every captured
message is:
  1. Logged with full raw_text repr (audit trail) including msg_id
  2. Skipped if dedup_store has already seen its msg_id
  3. Passed through parse_tip()
  4. Logged again as a structured Tip (incl. event_id and each_way)
  5. Handed to the orchestrator with the event_id for grouped logging
     and the watcher_state for classification registration
  6. Marked in dedup_store regardless of how processing finished

A parse failure or any pipeline error does NOT crash the listener — we log
loudly and keep going. In production a single malformed alert or a
transient Betfair hiccup must not take the whole system offline.

Clean shutdown is wired for both SIGINT (Ctrl+C) and SIGTERM (`kill <PID>`).
On shutdown we cancel every background task, await each cleanly, logout
from Betfair, and disconnect Telegram.
"""
import asyncio
import logging
import os
import signal
import sys
from typing import Optional

from telethon import TelegramClient, events

from src.betfair_auth import get_client
from src.admin_bot import make_admin_bot
from src.alerter import Alerter
from src.config import (
    API_ID,
    API_HASH,
    SESSION_PATH,
    LOG_FILE,
    ADMIN_BOT_TOKEN,
    ADMIN_BOT_SESSION_PATH,
    EXTRA_ADMIN_USER_IDS,
    MANUAL_PLACEMENT_ENABLED,
)
from src.dedup import ProcessedIdStore
from src.match_watcher import MatchWatcherState, periodic_match_watcher
from src.odds_gate import DECISIONS_CSV, get_stake_for_tip
from src.stake_config import StakeConfig
from src.pending_placements import PendingPlacementsState, periodic_pending_retry
from src.orchestrator import (
    SessionKeeper,
    catchup_recent,
    handle_tip,
    new_event_id,
    periodic_reconcile,
)
from src.parser import TipParseError, parse_tip

# --- Tipstrr bot identity (captured during Phase 0 auth) ----------------------
TIPSTRR_BOT_CHAT_ID = 7912258241
TIPSTRR_BOT_USERNAME = "TipstrrTipsBot"

# --- Catch-up window ----------------------------------------------------------
# Tipstrr posts next-day tips the previous evening (~21:00 UK). A 24h lookback
# safely covers the case where the daemon has been off all day.
DEFAULT_CATCHUP_MINUTES = 24 * 60
CATCHUP_MINUTES = int(os.environ.get("CATCHUP_LOOKBACK_MINUTES", DEFAULT_CATCHUP_MINUTES))

# --- Periodic reconcile window ------------------------------------------------
# Backstop against any class of disconnect that Telethon doesn't surface to
# the live event handler. 30min interval / 60min lookback is well beyond
# Telethon's typical reconnect time and within Telegram rate limits.
DEFAULT_RECONCILE_INTERVAL_SECONDS = 30 * 60
DEFAULT_RECONCILE_LOOKBACK_MINUTES = 60
RECONCILE_INTERVAL_SECONDS = int(
    os.environ.get("RECONCILE_INTERVAL_SECONDS", DEFAULT_RECONCILE_INTERVAL_SECONDS)
)
RECONCILE_LOOKBACK_MINUTES = int(
    os.environ.get("RECONCILE_LOOKBACK_MINUTES", DEFAULT_RECONCILE_LOOKBACK_MINUTES)
)

# --- Match watcher ------------------------------------------------------------
# 30s polling at 10 markets in flight = 0.33 req/sec, well under Betfair's
# ~5 req/sec listMarketBook ceiling. 6h max watch covers any UK racing window
# plus generous slack for late-running cards or transient market stuckness.
DEFAULT_WATCHER_POLL_INTERVAL_SECONDS = 30
# 30h covers the realistic worst case: Tipstrr posts ~21:00 UK previous
# evening, races run up to ~22:00 UK next day = up to ~25h between
# placement and race, plus buffer for late cards or stewards' inquiries.
# Timeout is a safety net for genuinely stuck markets, NOT the normal
# classification path (which fires on book.status=='CLOSED').
DEFAULT_WATCHER_MAX_WATCH_HOURS = 30.0
WATCHER_POLL_INTERVAL_SECONDS = int(
    os.environ.get("WATCHER_POLL_INTERVAL_SECONDS", DEFAULT_WATCHER_POLL_INTERVAL_SECONDS)
)
WATCHER_MAX_WATCH_HOURS = float(
    os.environ.get("WATCHER_MAX_WATCH_HOURS", DEFAULT_WATCHER_MAX_WATCH_HOURS)
)

# --- Pending placement retry (M4 item 3) --------------------------------------
# Retry pending tips every 5 minutes. Buffer of 60s past scheduled race-off
# before giving up, to absorb the typical gap between scheduled off and
# actual off. Both knobs env-overridable.
DEFAULT_PLACE_RETRY_INTERVAL_SECONDS = 5 * 60
DEFAULT_PLACE_RETRY_RACE_OFF_BUFFER_SECONDS = 60
PLACE_RETRY_INTERVAL_SECONDS = int(
    os.environ.get("PLACE_RETRY_INTERVAL_SECONDS", DEFAULT_PLACE_RETRY_INTERVAL_SECONDS)
)
PLACE_RETRY_RACE_OFF_BUFFER_SECONDS = int(
    os.environ.get(
        "PLACE_RETRY_RACE_OFF_BUFFER_SECONDS",
        DEFAULT_PLACE_RETRY_RACE_OFF_BUFFER_SECONDS,
    )
)

# --- Logging ------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("listener")

client = TelegramClient(str(SESSION_PATH), API_ID, API_HASH)

# Module-level state. Initialized in main() so a missing .env or network
# failure shows up as a clean startup error, not a 500-stack-frame Telethon
# decorator import error.
betfair_client = None
session_keeper = SessionKeeper()
stake_config: Optional[StakeConfig] = None
dedup_store: Optional[ProcessedIdStore] = None
watcher_state: Optional[MatchWatcherState] = None
pending_state: Optional[PendingPlacementsState] = None
alerter: Optional[Alerter] = None


@client.on(events.NewMessage(incoming=True, chats=TIPSTRR_BOT_CHAT_ID))
async def on_tipstrr_message(event):
    """Fires only for incoming messages from the Tipstrr bot's chat."""
    raw = event.raw_text or ""
    log.info(
        "tipstrr_msg | chat_id=%s | sender_id=%s | msg_id=%s | text=%r",
        event.chat_id,
        event.sender_id,
        event.id,
        raw,
    )

    if dedup_store is None:
        log.error(
            "orchestrator_skipped | dedup_store_not_initialized | msg_id=%s",
            event.id,
        )
        return

    if dedup_store.is_processed(event.id):
        log.info("dedup_skip | msg_id=%s — already processed", event.id)
        return

    try:
        if not raw.lstrip().startswith("NEW TIP ALERT"):
            log.info("non_tip_message_skipped | first_chars=%r", raw[:40])
            return

        try:
            tip = parse_tip(raw)
        except TipParseError as e:
            log.error("parse_failed | msg_id=%s | error=%s | raw=%r", event.id, e, raw)
            return

        event_id = new_event_id()
        log.info(
            "tip_parsed | event_id=%s | msg_id=%s | tipster=%s | date=%s | "
            "time=%s | track=%s | horse=%s | each_way=%s | stake=%d/%d | "
            "advised_odds=%.2f | bookmaker=%s",
            event_id,
            event.id,
            tip.tipster,
            tip.race_date.isoformat(),
            tip.race_time,
            tip.track,
            tip.horse,
            tip.is_each_way,
            tip.stake_units,
            tip.stake_total,
            tip.advised_odds,
            tip.bookmaker,
        )

        if betfair_client is None:
            log.error(
                "orchestrator_skipped | event_id=%s | betfair_client_not_initialized",
                event_id,
            )
            return
        if stake_config is not None and stake_config.is_paused():
            log.info(
                "tip_skipped_paused | event_id=%s | msg_id=%s | horse=%s",
                event_id, event.id, tip.horse,
            )
            return

        try:
            stake = get_stake_for_tip(tip, stake_config)
            handle_tip(
                tip, betfair_client, session_keeper, stake,
                event_id=event_id,
                watcher_state=watcher_state,
                pending_state=pending_state,
                enable_real_placement=MANUAL_PLACEMENT_ENABLED,
                alerter=alerter,
            )
        except Exception as e:
            log.exception(
                "orchestrator_unhandled_error | event_id=%s | error=%s",
                event_id, e,
            )
    finally:
        dedup_store.mark(event.id)


def _install_signal_handlers(loop: asyncio.AbstractEventLoop) -> None:
    """Make SIGINT and SIGTERM both trigger a clean shutdown via disconnect."""
    async def _shutdown():
        log.info("signal received — disconnecting")
        await client.disconnect()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, lambda: asyncio.create_task(_shutdown()))


async def _cancel_and_await(tasks: list[asyncio.Task]) -> None:
    """Cancel every task in the list and await each one, swallowing
    CancelledError. Used in main()'s finally block so shutdown is clean
    regardless of whether a task was already done, in flight, or already
    cancelled."""
    for task in tasks:
        task.cancel()
    for task in tasks:
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.warning(
                "background_task_shutdown_error | task=%s | error=%s",
                task.get_name(), e,
            )


async def main():
    global betfair_client, stake_config, dedup_store, watcher_state, pending_state, alerter

    log.info("betfair_login_start")
    betfair_client = get_client()
    stake_config = StakeConfig()
    dedup_store = ProcessedIdStore()
    watcher_state = MatchWatcherState()
    pending_state = PendingPlacementsState()
    snap = stake_config.snapshot()
    log.info(
        "betfair_login_ok | stake_ew=%.2f | stake_win=%.2f | paused=%s | "
        "dedup_loaded=%d | watcher_loaded=%d | pending_loaded=%d",
        snap.stake_ew_aud, snap.stake_win_aud, snap.paused,
        len(dedup_store), len(watcher_state), len(pending_state),
    )

    await client.start()
    me = await client.get_me()
    log.info(
        "connected as %s (id=%s) | filtering chat_id=%s (%s)",
        me.username or me.first_name,
        me.id,
        TIPSTRR_BOT_CHAT_ID,
        TIPSTRR_BOT_USERNAME,
    )
    log.info(
        "manual_placement_enabled | %s | %s",
        MANUAL_PLACEMENT_ENABLED,
        "REAL BETS WILL BE PLACED ON BETFAIR"
        if MANUAL_PLACEMENT_ENABLED
        else "simulation mode (no real bets)",
    )

    # Backfill alerts that arrived while the daemon was offline. Watcher
    # state threaded so catchup placements also get registered for
    # classification.
    try:
        await catchup_recent(
            telegram_client=client,
            chat_id=TIPSTRR_BOT_CHAT_ID,
            betfair_client=betfair_client,
            session=session_keeper,
            stake_config=stake_config,
            lookback_minutes=CATCHUP_MINUTES,
            dedup_store=dedup_store,
            watcher_state=watcher_state,
            pending_state=pending_state,
            enable_real_placement=MANUAL_PLACEMENT_ENABLED,
        )
    except Exception as e:
        log.exception("catchup_failed | error=%s", e)

    # Spawn background tasks. Cancelled cleanly on shutdown.
    background_tasks: list[asyncio.Task] = []

    background_tasks.append(asyncio.create_task(
        periodic_reconcile(
            telegram_client=client,
            chat_id=TIPSTRR_BOT_CHAT_ID,
            betfair_client=betfair_client,
            session=session_keeper,
            stake_config=stake_config,
            dedup_store=dedup_store,
            interval_seconds=RECONCILE_INTERVAL_SECONDS,
            lookback_minutes=RECONCILE_LOOKBACK_MINUTES,
            watcher_state=watcher_state,
            pending_state=pending_state,
            enable_real_placement=MANUAL_PLACEMENT_ENABLED,
            alerter=alerter,
        ),
        name="periodic_reconcile",
    ))

    background_tasks.append(asyncio.create_task(
        periodic_match_watcher(
            betfair_client=betfair_client,
            state=watcher_state,
            csv_path=DECISIONS_CSV,
            interval_seconds=WATCHER_POLL_INTERVAL_SECONDS,
            max_watch_hours=WATCHER_MAX_WATCH_HOURS,
        ),
        name="periodic_match_watcher",
    ))

    background_tasks.append(asyncio.create_task(
        periodic_pending_retry(
            betfair_client=betfair_client,
            session=session_keeper,
            stake_config=stake_config,
            pending_state=pending_state,
            watcher_state=watcher_state,
            interval_seconds=PLACE_RETRY_INTERVAL_SECONDS,
            race_off_buffer_seconds=PLACE_RETRY_RACE_OFF_BUFFER_SECONDS,
            enable_real_placement=MANUAL_PLACEMENT_ENABLED,
            alerter=alerter,
        ),
        name="periodic_pending_retry",
    ))

    # Admin bot (M4 item 5b): separate Telethon client in bot mode, runs
    # in this same event loop. The account owner's user ID is derived from the main
    # client's session (it IS the account owner's account). EXTRA_ADMIN_USER_IDS adds
    # dev/test access for the developer without weakening prod auth.
    admin_bot_client = None
    if ADMIN_BOT_TOKEN:
        authorized_ids = {me.id} | EXTRA_ADMIN_USER_IDS
        try:
            admin_bot_client = await make_admin_bot(
                api_id=API_ID,
                api_hash=API_HASH,
                bot_token=ADMIN_BOT_TOKEN,
                session_path=ADMIN_BOT_SESSION_PATH,
                authorized_user_ids=authorized_ids,
                stake_config=stake_config,
                pending_state=pending_state,
                watcher_state=watcher_state,
            )
        except Exception as e:
            log.exception("admin_bot_start_failed | error=%s", e)
    else:
        log.info("admin_bot_disabled | reason=ADMIN_BOT_TOKEN_not_set")

    # Alerter (M4 item 8a): sends critical placement-failure alerts via
    # the admin bot to both the account owner and any EXTRA_ADMIN_USER_IDS. Only
    # constructed if the admin bot is live; otherwise alerts are no-ops.
    if admin_bot_client is not None:
        alerter = Alerter(
            bot_client=admin_bot_client,
            recipients=sorted(authorized_ids),
        )
        log.info(
            "alerter_started | recipients=%s",
            sorted(authorized_ids),
        )
    else:
        log.info("alerter_disabled | reason=admin_bot_not_running")

    _install_signal_handlers(asyncio.get_running_loop())

    log.info("listening — Ctrl+C or kill to stop")
    try:
        await client.run_until_disconnected()
    finally:
        await _cancel_and_await(background_tasks)
        if admin_bot_client is not None:
            try:
                await admin_bot_client.disconnect()
                log.info("admin_bot_disconnect_ok")
            except Exception as e:
                log.warning("admin_bot_disconnect_failed | error=%s", e)
        if betfair_client is not None:
            try:
                betfair_client.logout()
                log.info("betfair_logout_ok")
            except Exception as e:
                log.warning("betfair_logout_failed | error=%s", e)
        log.info("shutdown")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("shutdown (KeyboardInterrupt)")
