"""Loads config from config/.env. Single source of truth for env-derived paths."""
import os
from pathlib import Path
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / "config" / ".env")

API_ID = int(os.environ["TELEGRAM_API_ID"])
API_HASH = os.environ["TELEGRAM_API_HASH"]

SESSION_PATH = PROJECT_ROOT / os.environ.get(
    "TELEGRAM_SESSION_NAME", "data/tipstrr_listener"
)
SESSION_PATH.parent.mkdir(parents=True, exist_ok=True)

LOG_DIR = PROJECT_ROOT / "logs"
LOG_DIR.mkdir(exist_ok=True)
LOG_FILE = LOG_DIR / "listener.log"

# --- Admin bot (M4 item 5b) --------------------------------------------------
# Bot token from @BotFather. If unset, the admin bot is disabled and the
# daemon runs without it (listener and pending retry still work).
ADMIN_BOT_TOKEN = (os.environ.get("ADMIN_BOT_TOKEN") or "").strip() or None

# Extra Telegram user IDs allowed to issue admin commands on top of the
# user the listener is logged in as (the account owner is implicit). Used during dev
# to let the developer's own account test the bot before handover. Comma-separated
# integers, e.g. "123456789,987654321". Empty by default.
_extra_raw = (os.environ.get("EXTRA_ADMIN_USER_IDS") or "").strip()
EXTRA_ADMIN_USER_IDS: set[int] = (
    {int(x.strip()) for x in _extra_raw.split(",") if x.strip()}
    if _extra_raw else set()
)

# Separate session file for the admin bot (must not share with the
# user-account listener session).
ADMIN_BOT_SESSION_PATH = PROJECT_ROOT / os.environ.get(
    "ADMIN_BOT_SESSION_NAME", "data/admin_bot_session"
)
ADMIN_BOT_SESSION_PATH.parent.mkdir(parents=True, exist_ok=True)

# --- Real placement flag (M4 item 4b) ----------------------------------------
# When True, the orchestrator calls Betfair's place_orders API for every
# DecisionRecord it generates, attempting real BSP placement. When False
# (default), DecisionRecords are logged + persisted to CSV but NO real
# bets are placed — full simulation mode preserved for safety.
#
# Toggling to True requires an explicit edit to config/.env AND a daemon
# restart. There is no hot toggle; flipping live placement on must be a
# deliberate operator action.
MANUAL_PLACEMENT_ENABLED = (
    os.environ.get("MANUAL_PLACEMENT_ENABLED", "false").strip().lower() == "true"
)
