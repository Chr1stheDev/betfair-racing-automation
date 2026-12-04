"""
Admin Telegram bot. Separate bot account (created via @BotFather),
runs in the same daemon process as the listener. Only obeys commands
from authorized sender IDs (the account owner plus any EXTRA_ADMIN_USER_IDS).

Seven commands:
  /setstake N           set total stake for both bet types (AUD)
  /setstake_ew N        set stake for each-way only (AUD)
  /setstake_win N       set stake for Win-only (AUD)
  /status               current config + pending/watching counts
  /pause                halt new placements
  /resume               resume placements
  /report YYYY-MM-DD    pull a daily report inline

Stake/pause mutations write through to the shared StakeConfig instance
that the listener and pending retry task read on every tip. Changes
take effect within seconds without daemon restart.

Architecture: pure synchronous cmd_* handlers (testable without Telethon)
plus a thin async wrapper make_admin_bot that attaches them to a bot-mode
TelegramClient. /report is async because it shells out to daily_report
via asyncio.create_subprocess_exec.

Unauthorized messages produce no reply (silent reject) but are logged.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import date
from pathlib import Path
from typing import Iterable, Optional


log = logging.getLogger("admin_bot")


# Telegram hard limit is 4096 chars; leave headroom for ``` code-fence
# wrapping when forwarding daily_report output.
REPORT_TRUNCATE_AT = 3900

# Subprocess timeout for /report. Daily report runs over a CSV + log
# scan; 30s is generous and prevents a stuck child from blocking the bot.
REPORT_TIMEOUT_SECONDS = 30.0


# ---------------------------------------------------------------------------
# Regex patterns
# ---------------------------------------------------------------------------

# Matches /setstake, /setstake_ew, /setstake_win, optionally @botname,
# optionally followed by an argument. Alternation tries longest first
# so /setstake_ew doesn't get mis-captured as /setstake with bad args.
_STAKE_RE = re.compile(
    r"^/(?P<cmd>setstake(?:_ew|_win)?)(?:@\w+)?(?:\s+(?P<val>\S+))?\s*$"
)
_PAUSE_RE = re.compile(r"^/pause(?:@\w+)?\s*$")
_RESUME_RE = re.compile(r"^/resume(?:@\w+)?\s*$")
_STATUS_RE = re.compile(r"^/status(?:@\w+)?\s*$")
_REPORT_RE = re.compile(r"^/report(?:@\w+)?(?:\s+(?P<date>\S+))?\s*$")


# ---------------------------------------------------------------------------
# Authorization
# ---------------------------------------------------------------------------

def is_authorized(sender_id: int, authorized_user_ids: Iterable[int]) -> bool:
    return sender_id in set(authorized_user_ids)


def _reject_unauthorized(cmd: str, sender_id: int) -> None:
    log.warning("admin_unauthorized | cmd=%s | sender_id=%s", cmd, sender_id)


# ---------------------------------------------------------------------------
# Pure command handlers (sync, testable without Telethon)
# ---------------------------------------------------------------------------

def cmd_setstake(
    text: str,
    sender_id: int,
    authorized_user_ids: Iterable[int],
    stake_config,
) -> Optional[str]:
    """Handle /setstake, /setstake_ew, /setstake_win.

    Returns reply text on success or user-visible error. Returns None
    when the text doesn't look like a setstake command or when the
    sender isn't authorized (silent reject).
    """
    m = _STAKE_RE.match(text or "")
    if not m:
        return None

    if not is_authorized(sender_id, authorized_user_ids):
        _reject_unauthorized(m.group("cmd"), sender_id)
        return None

    cmd = m.group("cmd")
    val_str = m.group("val")

    if val_str is None:
        return f"Usage: /{cmd} N  (e.g. /{cmd} 25)"

    try:
        value = float(val_str)
    except ValueError:
        return f"Invalid number: {val_str!r}"

    try:
        if cmd == "setstake":
            stake_config.set_stake_both(value)
            scope = "both"
            reply = f"Stake set to AUD {value:.2f} for both EW and Win-only."
        elif cmd == "setstake_ew":
            stake_config.set_stake_ew(value)
            scope = "ew"
            reply = f"EW stake set to AUD {value:.2f}."
        else:  # setstake_win
            stake_config.set_stake_win(value)
            scope = "win"
            reply = f"Win-only stake set to AUD {value:.2f}."
    except ValueError as e:
        return f"Rejected: {e}"

    log.info(
        "admin_setstake | sender_id=%s | scope=%s | value=%.2f",
        sender_id, scope, value,
    )
    return reply


def cmd_pause(
    text: str,
    sender_id: int,
    authorized_user_ids: Iterable[int],
    stake_config,
) -> Optional[str]:
    if not _PAUSE_RE.match(text or ""):
        return None
    if not is_authorized(sender_id, authorized_user_ids):
        _reject_unauthorized("pause", sender_id)
        return None
    stake_config.pause()
    log.info("admin_pause | sender_id=%s", sender_id)
    return "Paused. New placements halted; existing bets still settle."


def cmd_resume(
    text: str,
    sender_id: int,
    authorized_user_ids: Iterable[int],
    stake_config,
) -> Optional[str]:
    if not _RESUME_RE.match(text or ""):
        return None
    if not is_authorized(sender_id, authorized_user_ids):
        _reject_unauthorized("resume", sender_id)
        return None
    stake_config.resume()
    log.info("admin_resume | sender_id=%s", sender_id)
    return "Resumed. Placements active."


def cmd_status(
    text: str,
    sender_id: int,
    authorized_user_ids: Iterable[int],
    stake_config,
    pending_state=None,
    watcher_state=None,
) -> Optional[str]:
    if not _STATUS_RE.match(text or ""):
        return None
    if not is_authorized(sender_id, authorized_user_ids):
        _reject_unauthorized("status", sender_id)
        return None
    snap = stake_config.snapshot()
    lines = [
        f"Stake EW:  AUD {snap.stake_ew_aud:.2f}",
        f"Stake Win: AUD {snap.stake_win_aud:.2f}",
        f"Paused:    {snap.paused}",
    ]
    if pending_state is not None:
        lines.append(f"Pending:   {len(pending_state)} tips awaiting retry")
    if watcher_state is not None:
        lines.append(f"Watching:  {len(watcher_state)} bets in flight")
    log.info("admin_status | sender_id=%s", sender_id)
    return "\n".join(lines)


def parse_report_date(text: str) -> Optional[date]:
    """Parse /report [YYYY-MM-DD]. Returns the date, or None if the text
    isn't a /report command. Raises ValueError on bad date format.
    Defaults to today when no date argument is given."""
    m = _REPORT_RE.match(text or "")
    if not m:
        return None
    date_str = m.group("date")
    if date_str is None:
        return date.today()
    return date.fromisoformat(date_str)


async def cmd_report(
    text: str,
    sender_id: int,
    authorized_user_ids: Iterable[int],
    project_root: Path,
) -> Optional[str]:
    """Handle /report YYYY-MM-DD. Async because it shells out via
    asyncio.create_subprocess_exec to keep the bot's event loop free."""
    if not _REPORT_RE.match(text or ""):
        return None
    if not is_authorized(sender_id, authorized_user_ids):
        _reject_unauthorized("report", sender_id)
        return None

    try:
        target_date = parse_report_date(text)
    except ValueError as e:
        return f"Invalid date format: {e}. Expected YYYY-MM-DD."

    if target_date is None:
        return "Usage: /report YYYY-MM-DD"

    log.info(
        "admin_report | sender_id=%s | date=%s",
        sender_id, target_date.isoformat(),
    )

    try:
        proc = await asyncio.create_subprocess_exec(
            "python", "-m", "src.scripts.daily_report", target_date.isoformat(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(project_root),
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=REPORT_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            proc.kill()
            log.warning("admin_report_timeout | date=%s", target_date.isoformat())
            return f"Report timed out after {REPORT_TIMEOUT_SECONDS:.0f}s."

        output = stdout.decode("utf-8", errors="replace")
        if not output.strip():
            err = stderr.decode("utf-8", errors="replace")
            return (
                f"Report produced no output. stderr: {err[:500]}"
                if err.strip()
                else "Report produced no output."
            )

        if len(output) > REPORT_TRUNCATE_AT:
            output = output[:REPORT_TRUNCATE_AT] + "\n...(truncated)"

        return f"```\n{output}\n```"
    except FileNotFoundError as e:
        log.exception("admin_report_subprocess_missing | error=%s", e)
        return f"Report subprocess unavailable: {e}"
    except Exception as e:
        log.exception("admin_report_failed | error=%s", e)
        return f"Report failed: {e}"


# ---------------------------------------------------------------------------
# Telethon wrapper
# ---------------------------------------------------------------------------

async def make_admin_bot(
    api_id: int,
    api_hash: str,
    bot_token: str,
    session_path,
    authorized_user_ids,
    stake_config,
    pending_state=None,
    watcher_state=None,
    project_root: Optional[Path] = None,
):
    """Create, register handlers on, and start the admin bot. Returns
    the started TelegramClient. Caller awaits client.disconnect() at
    shutdown."""
    from telethon import TelegramClient, events

    if project_root is None:
        project_root = Path(__file__).resolve().parent.parent

    client = TelegramClient(str(session_path), api_id, api_hash)

    @client.on(events.NewMessage(pattern=r"^/setstake"))
    async def _h_setstake(event):
        reply = cmd_setstake(
            event.raw_text or "", event.sender_id,
            authorized_user_ids, stake_config,
        )
        if reply is not None:
            await event.reply(reply)

    @client.on(events.NewMessage(pattern=r"^/pause"))
    async def _h_pause(event):
        reply = cmd_pause(
            event.raw_text or "", event.sender_id,
            authorized_user_ids, stake_config,
        )
        if reply is not None:
            await event.reply(reply)

    @client.on(events.NewMessage(pattern=r"^/resume"))
    async def _h_resume(event):
        reply = cmd_resume(
            event.raw_text or "", event.sender_id,
            authorized_user_ids, stake_config,
        )
        if reply is not None:
            await event.reply(reply)

    @client.on(events.NewMessage(pattern=r"^/status"))
    async def _h_status(event):
        reply = cmd_status(
            event.raw_text or "", event.sender_id, authorized_user_ids,
            stake_config, pending_state, watcher_state,
        )
        if reply is not None:
            await event.reply(reply)

    @client.on(events.NewMessage(pattern=r"^/report"))
    async def _h_report(event):
        reply = await cmd_report(
            event.raw_text or "", event.sender_id,
            authorized_user_ids, project_root,
        )
        if reply is not None:
            await event.reply(reply, parse_mode="md")

    await client.start(bot_token=bot_token)
    me = await client.get_me()
    log.info(
        "admin_bot_started | bot_username=@%s | authorized_user_ids=%s",
        me.username, sorted(set(authorized_user_ids)),
    )
    return client
