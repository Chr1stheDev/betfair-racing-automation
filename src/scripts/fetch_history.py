"""Fetch the last N messages from the Tipstrr bot chat. Read-only.

Runs alongside the listener safely — Telethon handles concurrent session reads.
Outputs to stdout AND appends to logs/listener.log so we have an audit trail
of when this was run and what it returned.

Usage:
    python -m src.scripts.fetch_history          # last 20 messages
    python -m src.scripts.fetch_history 50       # last 50
"""
from __future__ import annotations

import asyncio
import logging
import sys

from telethon import TelegramClient

from src.config import API_ID, API_HASH, SESSION_PATH, LOG_FILE
from src.listener import TIPSTRR_BOT_CHAT_ID, TIPSTRR_BOT_USERNAME
from src.parser import TipParseError, parse_tip

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("fetch_history")


async def main(limit: int) -> None:
    client = TelegramClient(str(SESSION_PATH), API_ID, API_HASH)
    await client.connect()
    if not await client.is_user_authorized():
        log.error("session not authorized — run the listener first to authenticate")
        return

    log.info("fetching last %d messages from %s (chat_id=%s)",
             limit, TIPSTRR_BOT_USERNAME, TIPSTRR_BOT_CHAT_ID)

    messages = []
    async for msg in client.iter_messages(TIPSTRR_BOT_CHAT_ID, limit=limit):
        messages.append(msg)

    log.info("retrieved %d messages", len(messages))

    parsed_count = 0
    failed_count = 0
    skipped_count = 0

    # iter_messages yields newest-first; reverse for chronological reading.
    for msg in reversed(messages):
        ts = msg.date.strftime("%Y-%m-%d %H:%M:%S %Z")
        text = msg.text or ""
        log.info("history_msg | ts=%s | id=%s | text=%r", ts, msg.id, text)

        if not text.lstrip().startswith("NEW TIP ALERT"):
            skipped_count += 1
            continue

        try:
            tip = parse_tip(text)
        except TipParseError as e:
            log.error("history_parse_failed | id=%s | error=%s", msg.id, e)
            failed_count += 1
            continue

        log.info(
            "history_tip_parsed | id=%s | tipster=%s | date=%s | time=%s | "
            "track=%s | horse=%s | stake=%d/%d | advised_odds=%.2f | bookmaker=%s",
            msg.id,
            tip.tipster,
            tip.race_date.isoformat(),
            tip.race_time,
            tip.track,
            tip.horse,
            tip.stake_units,
            tip.stake_total,
            tip.advised_odds,
            tip.bookmaker,
        )
        parsed_count += 1

    log.info(
        "summary | total=%d | tip_alerts_parsed=%d | parse_failed=%d | non_tip_skipped=%d",
        len(messages), parsed_count, failed_count, skipped_count,
    )

    await client.disconnect()


if __name__ == "__main__":
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    asyncio.run(main(limit))
