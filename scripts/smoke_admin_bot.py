"""scripts/smoke_admin_bot.py — standalone admin bot smoke test.

Boots ONLY the admin bot. No Tipstrr listener, no Betfair, no live
config/stake.json (uses an isolated tmp StakeConfig). For verifying
the bot's command flow end-to-end with a real Telegram connection
before any full-daemon integration.

Usage:
    PYTHONPATH=. python scripts/smoke_admin_bot.py
Ctrl-C to stop.
"""

import asyncio
import logging
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.admin_bot import make_admin_bot
from src.config import (
    ADMIN_BOT_SESSION_PATH,
    ADMIN_BOT_TOKEN,
    API_HASH,
    API_ID,
    EXTRA_ADMIN_USER_IDS,
)
from src.stake_config import StakeConfig


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
log = logging.getLogger("smoke_admin_bot")


async def main():
    if not ADMIN_BOT_TOKEN:
        log.error("ADMIN_BOT_TOKEN not set in config/.env")
        sys.exit(1)
    if not EXTRA_ADMIN_USER_IDS:
        log.error(
            "EXTRA_ADMIN_USER_IDS not set — no listener session in this "
            "smoke test, so your user ID must be in the authorized set."
        )
        sys.exit(1)

    # Isolated StakeConfig so live config/stake.json is untouched.
    tmp_root = Path(tempfile.mkdtemp(prefix="smoke_admin_bot_"))
    stake_path = tmp_root / "stake.json"
    stake_config = StakeConfig(path=stake_path)
    log.info("smoke_stake_path | %s", stake_path)

    authorized = set(EXTRA_ADMIN_USER_IDS)
    log.info("authorized_user_ids | %s", sorted(authorized))

    client = await make_admin_bot(
        api_id=API_ID,
        api_hash=API_HASH,
        bot_token=ADMIN_BOT_TOKEN,
        session_path=ADMIN_BOT_SESSION_PATH,
        authorized_user_ids=authorized,
        stake_config=stake_config,
        pending_state=None,
        watcher_state=None,
    )

    log.info(
        "smoke_running | DM the bot in Telegram and try commands. Ctrl-C to stop."
    )
    try:
        await client.run_until_disconnected()
    finally:
        await client.disconnect()
        log.info("smoke_stopped")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("interrupted")
