"""
Critical-event alerter. Sends Telegram messages via the admin bot
to authorized recipients when CRITICAL_PLACEMENT_FAILURE (or later
categories) fire from the orchestrator.

Sync-callable from anywhere; .notify() schedules the actual Telegram
send via asyncio.create_task on the running event loop so the caller
(typically try_place_tip in the orchestrator) never blocks on network
IO. Per-category 1/hour throttle prevents a stuck condition (e.g.
INSUFFICIENT_FUNDS that keeps re-firing on every tip) from flooding
the operator\'s DMs.

Categories registered in M4:
  - placement_critical: PlacementResult.is_critical from item 4a
    (INSUFFICIENT_FUNDS, INVALID_APP_KEY, SERVICE_BUSY, etc.)

Adding new categories requires no plumbing changes — pass a fresh
category string to .notify() and it\'ll throttle independently of
existing ones.

Throttle state lives in memory; daemon restart resets it. That\'s
intentional: on restart we want a fresh alert if the condition is
still active.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Iterable


log = logging.getLogger("alerter")


# Default throttle window per category. Matches M4 spec
# ("per-category 1/hour throttle"). Configurable per Alerter instance
# for testability.
DEFAULT_THROTTLE_SECONDS = 3600


class Alerter:
    """Sends categorised Telegram alerts via a Telethon bot client.

    Construction is sync. .notify() is sync and non-blocking — the
    actual send is scheduled on the running asyncio event loop via
    create_task. Caller must be inside an async context (which all
    orchestrator code paths are, via the listener\'s event loop).
    """

    def __init__(
        self,
        bot_client,
        recipients: Iterable[int],
        throttle_seconds: int = DEFAULT_THROTTLE_SECONDS,
    ) -> None:
        self._client = bot_client
        self._recipients = list(recipients)
        self._throttle = throttle_seconds
        self._last_sent: dict[str, float] = {}

    def notify(self, category: str, text: str) -> bool:
        """Schedule a Telegram alert for `category` with body `text`.

        Returns True if the alert was dispatched (one create_task per
        recipient), False if throttled or no event loop was running.
        Throttle is per-category: hitting category A doesn\'t affect
        category B\'s window.
        """
        now = time.monotonic()
        last = self._last_sent.get(category)
        if last is not None and now - last < self._throttle:
            remaining = self._throttle - (now - last)
            log.info(
                "alert_throttled | category=%s | wait_seconds=%.0f",
                category, remaining,
            )
            return False

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # Called from sync context with no event loop (unit test,
            # script). Log and skip — we can\'t schedule the send.
            log.warning(
                "alert_no_event_loop | category=%s | skipping",
                category,
            )
            return False

        # Update throttle BEFORE scheduling so a tight error loop
        # doesn\'t fire 1000 alerts before the first one returns.
        self._last_sent[category] = now

        if not self._recipients:
            log.warning("alert_no_recipients | category=%s", category)
            return False

        for recipient_id in self._recipients:
            loop.create_task(self._send(category, recipient_id, text))

        log.info(
            "alert_dispatched | category=%s | recipients=%d",
            category, len(self._recipients),
        )
        return True

    async def _send(self, category: str, recipient_id: int, text: str) -> None:
        """Async send. Catches all exceptions — an alert failure must
        never bubble up and crash the event loop."""
        try:
            await self._client.send_message(recipient_id, text)
            log.info(
                "alert_sent | category=%s | recipient_id=%s",
                category, recipient_id,
            )
        except Exception as e:
            log.exception(
                "alert_send_failed | category=%s | recipient_id=%s | error=%s",
                category, recipient_id, e,
            )
