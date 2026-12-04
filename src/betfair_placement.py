"""
Betfair real-money placement.

Wraps betfairlightweight's place_orders for Betfair Starting Price (BSP)
back bets on Betfair AU. Used only when MANUAL_PLACEMENT_ENABLED=true in
config/.env; otherwise the daemon stays in simulation mode and never
calls into this module.

Order shape (client decision, 2026-10-11: every bet straight to BSP):
  - orderType = MARKET_ON_CLOSE: a pure BSP bet from the moment the tip
    arrives. No attempt to match at the advised odds first; the whole
    stake is matched at the Betfair Starting Price when the race goes off.
  - side = BACK
  - marketOnCloseOrder.liability = stake_aud (for a BACK bet the
    liability IS the stake; caller has already sized it via odds_gate)
  - `price` (advised odds, tick-rounded) is accepted for log/audit context
    only and is NOT sent to Betfair.

  History: 2026-05-20 to 2026-10-11 the bot placed a LIMIT order at the
  advised odds with persistenceType=MARKET_ON_CLOSE (unmatched remainder
  rolled to BSP at the off). The client retired that in favour of pure BSP.
  - customerOrderRef = deterministic SHA256 hash of natural key, prefix
    "m4-", 31 chars — same tip reprocessed produces same ref so Betfair
    server-side dedupes duplicates from daemon restarts.
  - customerStrategyRef = "tipstrr-m4" (tag for daily report grouping)

Synchronous: betfairlightweight is sync, and the orchestrator already
accepts blocking on Betfair calls (list_market_catalogue blocks too).
If perf becomes an issue, wrap in asyncio.to_thread at the call site.

Error categorisation:
  - accepted: Betfair returned bet_id, order is registered for BSP.
    Final settlement (size_matched, average_price_matched) happens at
    race off and isn't visible at placement time.
  - rejected: Betfair returned status=FAILURE at API or instruction level.
    error_code populated; some codes are CRITICAL (insufficient funds,
    invalid app key) and warrant immediate operator alert (item 8).
  - error: client raised an exception (network, timeout, bug). No bet
    placed; safe to retry on the next tip if conditions allow.

Never raises — all exceptions are caught and returned as PlacementResult.
Caller decides whether to retry / alert / abandon based on the result.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from typing import Optional

import betfairlightweight
from betfairlightweight.filters import market_on_close_order, place_instruction


log = logging.getLogger("betfair_placement")


# Tags every order so daily_report can group M4 bets distinctly from any
# manual bets placed in the same account.
CUSTOMER_STRATEGY_REF = "tipstrr-m4"

# Order type sent to Betfair. MARKET_ON_CLOSE = pure BSP bet.
ORDER_TYPE = "MARKET_ON_CLOSE"


# Error codes that mean the market is past the point of placement
# (race off, market closed). These are not retryable.
TERMINAL_ERROR_CODES = frozenset({
    "MARKET_NOT_OPEN_FOR_BETTING",
    "EVENT_CLOSED",
    "MARKET_SUSPENDED",
    "RUNNER_REMOVED",
})

# Error codes that indicate an operational problem requiring immediate
# operator attention. Item 8 hooks into this set for critical alerts.
CRITICAL_ERROR_CODES = frozenset({
    "INSUFFICIENT_FUNDS",
    "INVALID_APP_KEY",
    "NO_APP_KEY",
    "INVALID_SESSION_INFORMATION",
    "SERVICE_BUSY",
    "TOO_MUCH_DATA",
})


# Customer order ref allowed character set per Betfair API:
# alphanumeric, dash, underscore, period. Max 32 chars.
# We use "m4-" prefix + 28 hex chars from SHA256 = 31 chars total.
CUSTOMER_ORDER_REF_PREFIX = "m4-"
CUSTOMER_ORDER_REF_HASH_LEN = 28


@dataclass(frozen=True)
class PlacementResult:
    """Outcome of one place_orders call for one DecisionRecord."""

    bet_id: Optional[str]
    placement_status: str  # "accepted" | "rejected" | "error"
    error_code: Optional[str]
    error_msg: Optional[str]

    @property
    def is_success(self) -> bool:
        return self.placement_status == "accepted" and self.bet_id is not None

    @property
    def is_critical(self) -> bool:
        """True when this failure warrants an immediate operator alert."""
        return self.error_code in CRITICAL_ERROR_CODES

    @property
    def is_terminal(self) -> bool:
        """True when retrying this placement won't help (market closed etc)."""
        return self.error_code in TERMINAL_ERROR_CODES


def make_customer_order_ref(
    event_id: str,
    market_id: str,
    selection_id: int,
    bet_type: str,
) -> str:
    """Build a deterministic 31-char customer_order_ref.

    Same (event_id, market_id, selection_id, bet_type) tuple yields the
    same ref every time, so Betfair dedupes duplicates server-side if
    the daemon restarts mid-placement and reprocesses the same tip.
    """
    natural_key = f"{event_id}|{market_id}|{selection_id}|{bet_type}"
    digest = hashlib.sha256(natural_key.encode("utf-8")).hexdigest()
    return f"{CUSTOMER_ORDER_REF_PREFIX}{digest[:CUSTOMER_ORDER_REF_HASH_LEN]}"


def place_real_order(
    client: betfairlightweight.APIClient,
    *,
    event_id: str,
    market_id: str,
    selection_id: int,
    stake_aud: float,
    bet_type: str,
    price: Optional[float] = None,
) -> PlacementResult:
    """Place one BSP (MARKET_ON_CLOSE) back bet for `stake_aud`.

    The full stake is matched at the Betfair Starting Price when the
    race goes off. `price` is the advised odds, logged for context only;
    it is never sent to Betfair.

    Returns PlacementResult with bet_id on success, or error
    categorisation on failure. Never raises.

    Idempotent: same arguments produce the same customer_order_ref,
    so Betfair server-side rejects duplicates with a recognisable
    error code rather than placing the bet twice.
    """
    customer_order_ref = make_customer_order_ref(
        event_id, market_id, selection_id, bet_type,
    )

    instruction = place_instruction(
        order_type=ORDER_TYPE,
        selection_id=selection_id,
        side="BACK",
        market_on_close_order=market_on_close_order(liability=stake_aud),
        customer_order_ref=customer_order_ref,
    )

    advised_ref = f"{price:.2f}" if price is not None else "None"

    log.info(
        "place_orders_attempt | market_id=%s | selection_id=%s | bet_type=%s | "
        "order_type=%s | stake_aud=%.2f | advised_ref=%s | "
        "customer_order_ref=%s",
        market_id, selection_id, bet_type, ORDER_TYPE, stake_aud, advised_ref,
        customer_order_ref,
    )

    # 1. Make the API call. Any exception here is treated as a transient
    # error and reported as status=error (not rejected, which is reserved
    # for Betfair's own FAILURE responses).
    try:
        resp = client.betting.place_orders(
            market_id=market_id,
            instructions=[instruction],
            customer_strategy_ref=CUSTOMER_STRATEGY_REF,
        )
    except Exception as e:
        log.exception(
            "place_orders_exception | market_id=%s | selection_id=%s | error=%s",
            market_id, selection_id, e,
        )
        return PlacementResult(
            bet_id=None,
            placement_status="error",
            error_code="EXCEPTION",
            error_msg=str(e)[:500],
        )

    # 2-4. Parse the response inside a try/except. place_real_order's
    # contract is that it NEVER raises, so a placement problem can't crash
    # the caller (handle_tip). An unexpected response shape — e.g. an
    # attribute betfairlightweight names differently than we assume —
    # comes back as an error result, not an exception. This is exactly the
    # failure mode that crashed handle_tip on 2026-05-20 (resp had no
    # attribute instruction_reports), orphaning win-leg bets.
    try:
        # API-level status: the whole call may have been rejected (auth
        # failure, malformed instruction, etc).
        if resp.status != "SUCCESS":
            log.error(
                "place_orders_api_failure | market_id=%s | selection_id=%s | "
                "status=%s | error_code=%s",
                market_id, selection_id, resp.status, resp.error_code,
            )
            return PlacementResult(
                bet_id=None,
                placement_status="rejected",
                error_code=resp.error_code,
                error_msg=f"API status={resp.status}",
            )

        # Instruction-level status: the API call succeeded but this
        # specific instruction was rejected (BSP not eligible, market
        # closed, insufficient funds, etc).
        if not resp.place_instruction_reports:
            log.error(
                "place_orders_no_instruction_report | market_id=%s | "
                "selection_id=%s",
                market_id, selection_id,
            )
            return PlacementResult(
                bet_id=None,
                placement_status="error",
                error_code="NO_INSTRUCTION_REPORT",
                error_msg="API SUCCESS but place_instruction_reports empty",
            )

        report = resp.place_instruction_reports[0]
        if report.status != "SUCCESS":
            log.error(
                "place_orders_instruction_rejected | market_id=%s | "
                "selection_id=%s | status=%s | error_code=%s",
                market_id, selection_id, report.status, report.error_code,
            )
            return PlacementResult(
                bet_id=None,
                placement_status="rejected",
                error_code=report.error_code,
                error_msg=f"Instruction status={report.status}",
            )

        # Success — bet_id is registered as a BSP bet. The full stake is
        # matched at the Betfair Starting Price when the race goes off.
        bet_id = report.bet_id
        log.info(
            "place_orders_ok | market_id=%s | selection_id=%s | bet_type=%s | "
            "order_type=%s | bet_id=%s | stake_aud=%.2f | customer_order_ref=%s",
            market_id, selection_id, bet_type, ORDER_TYPE, bet_id, stake_aud,
            customer_order_ref,
        )
        return PlacementResult(
            bet_id=bet_id,
            placement_status="accepted",
            error_code=None,
            error_msg=None,
        )
    except Exception as e:
        log.exception(
            "place_orders_response_parse_error | market_id=%s | "
            "selection_id=%s | error=%s",
            market_id, selection_id, e,
        )
        return PlacementResult(
            bet_id=None,
            placement_status="error",
            error_code="RESPONSE_PARSE_ERROR",
            error_msg=str(e)[:500],
        )
