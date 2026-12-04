"""Unit tests for src/admin_bot.py.

Tests only the pure cmd_* functions (sync) and parse_report_date.
The Telethon wrapper make_admin_bot is integration-tested at deploy.
The async /report subprocess path is exercised via asyncio.run()
on the auth-reject and bad-date paths only; the subprocess itself
isn't mocked because daily_report's CLI surface is stable enough
to trust at deploy.
"""

from __future__ import annotations

import asyncio
from datetime import date
from pathlib import Path

import pytest

from src.admin_bot import (
    cmd_pause,
    cmd_report,
    cmd_resume,
    cmd_setstake,
    cmd_status,
    is_authorized,
    parse_report_date,
)
from src.stake_config import DEFAULT_STAKE_EW_AUD, DEFAULT_STAKE_WIN_AUD, StakeConfig


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

OWNER = 100
DEVELOPER = 200
STRANGER = 999
AUTHORIZED = {OWNER, DEVELOPER}


def _cfg(tmp_path) -> StakeConfig:
    return StakeConfig(path=tmp_path / "stake.json")


# ---------------------------------------------------------------------------
# is_authorized
# ---------------------------------------------------------------------------

def test_is_authorized_true_for_member():
    assert is_authorized(OWNER, AUTHORIZED) is True
    assert is_authorized(DEVELOPER, AUTHORIZED) is True


def test_is_authorized_false_for_non_member():
    assert is_authorized(STRANGER, AUTHORIZED) is False


def test_is_authorized_empty_set_rejects_all():
    assert is_authorized(OWNER, set()) is False


# ---------------------------------------------------------------------------
# /setstake variants
# ---------------------------------------------------------------------------

def test_setstake_authorized_updates_both(tmp_path):
    cfg = _cfg(tmp_path)
    reply = cmd_setstake("/setstake 30", OWNER, AUTHORIZED, cfg)
    assert reply == "Stake set to AUD 30.00 for both EW and Win-only."
    assert cfg.get_stake_ew() == 30.0
    assert cfg.get_stake_win() == 30.0


def test_setstake_ew_only_updates_ew(tmp_path):
    cfg = _cfg(tmp_path)
    reply = cmd_setstake("/setstake_ew 12.50", OWNER, AUTHORIZED, cfg)
    assert reply == "EW stake set to AUD 12.50."
    assert cfg.get_stake_ew() == 12.50
    assert cfg.get_stake_win() == DEFAULT_STAKE_WIN_AUD


def test_setstake_win_only_updates_win(tmp_path):
    cfg = _cfg(tmp_path)
    reply = cmd_setstake("/setstake_win 17", OWNER, AUTHORIZED, cfg)
    assert reply == "Win-only stake set to AUD 17.00."
    assert cfg.get_stake_win() == 17.0
    assert cfg.get_stake_ew() == DEFAULT_STAKE_EW_AUD


def test_setstake_unauthorized_silent_and_no_mutation(tmp_path):
    cfg = _cfg(tmp_path)
    reply = cmd_setstake("/setstake 30", STRANGER, AUTHORIZED, cfg)
    assert reply is None
    assert cfg.get_stake_ew() == DEFAULT_STAKE_EW_AUD
    assert cfg.get_stake_win() == DEFAULT_STAKE_WIN_AUD


def test_setstake_missing_arg_returns_usage(tmp_path):
    cfg = _cfg(tmp_path)
    reply = cmd_setstake("/setstake", OWNER, AUTHORIZED, cfg)
    assert reply is not None and reply.startswith("Usage:")


def test_setstake_non_numeric_arg_returns_error(tmp_path):
    cfg = _cfg(tmp_path)
    reply = cmd_setstake("/setstake abc", OWNER, AUTHORIZED, cfg)
    assert reply is not None and "Invalid number" in reply


def test_setstake_negative_arg_rejected_by_stake_config(tmp_path):
    cfg = _cfg(tmp_path)
    reply = cmd_setstake("/setstake -5", OWNER, AUTHORIZED, cfg)
    assert reply is not None and reply.startswith("Rejected:")
    # State unchanged.
    assert cfg.get_stake_ew() == DEFAULT_STAKE_EW_AUD


def test_setstake_with_botname_suffix_matches(tmp_path):
    cfg = _cfg(tmp_path)
    reply = cmd_setstake("/setstake@MyBot 25", OWNER, AUTHORIZED, cfg)
    assert reply is not None and "25.00" in reply


def test_setstake_not_a_setstake_command_returns_none(tmp_path):
    cfg = _cfg(tmp_path)
    assert cmd_setstake("/pause", OWNER, AUTHORIZED, cfg) is None
    assert cmd_setstake("hello", OWNER, AUTHORIZED, cfg) is None


# ---------------------------------------------------------------------------
# /pause and /resume
# ---------------------------------------------------------------------------

def test_pause_authorized_sets_paused_true(tmp_path):
    cfg = _cfg(tmp_path)
    reply = cmd_pause("/pause", OWNER, AUTHORIZED, cfg)
    assert reply is not None and "Paused" in reply
    assert cfg.is_paused() is True


def test_pause_unauthorized_silent_no_mutation(tmp_path):
    cfg = _cfg(tmp_path)
    reply = cmd_pause("/pause", STRANGER, AUTHORIZED, cfg)
    assert reply is None
    assert cfg.is_paused() is False


def test_resume_authorized_sets_paused_false(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.pause()
    reply = cmd_resume("/resume", OWNER, AUTHORIZED, cfg)
    assert reply is not None and "Resumed" in reply
    assert cfg.is_paused() is False


def test_pause_with_botname_matches(tmp_path):
    cfg = _cfg(tmp_path)
    reply = cmd_pause("/pause@MyBot", OWNER, AUTHORIZED, cfg)
    assert reply is not None
    assert cfg.is_paused() is True


def test_pause_not_a_pause_command_returns_none(tmp_path):
    cfg = _cfg(tmp_path)
    assert cmd_pause("/status", OWNER, AUTHORIZED, cfg) is None
    assert cmd_pause("pause", OWNER, AUTHORIZED, cfg) is None


# ---------------------------------------------------------------------------
# /status
# ---------------------------------------------------------------------------

def test_status_authorized_returns_config_snapshot(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.set_stake_ew(15.0)
    cfg.set_stake_win(20.0)
    reply = cmd_status("/status", OWNER, AUTHORIZED, cfg)
    assert reply is not None
    assert "Stake EW:  AUD 15.00" in reply
    assert "Stake Win: AUD 20.00" in reply
    assert "Paused:    False" in reply


def test_status_with_pending_and_watcher_includes_counts(tmp_path):
    cfg = _cfg(tmp_path)

    class FakeContainer:
        def __init__(self, n):
            self._n = n
        def __len__(self):
            return self._n

    reply = cmd_status(
        "/status", OWNER, AUTHORIZED, cfg,
        pending_state=FakeContainer(3),
        watcher_state=FakeContainer(5),
    )
    assert reply is not None
    assert "Pending:   3 tips" in reply
    assert "Watching:  5 bets" in reply


def test_status_unauthorized_silent(tmp_path):
    cfg = _cfg(tmp_path)
    assert cmd_status("/status", STRANGER, AUTHORIZED, cfg) is None


# ---------------------------------------------------------------------------
# parse_report_date
# ---------------------------------------------------------------------------

def test_parse_report_date_iso_format():
    assert parse_report_date("/report 2026-05-18") == date(2026, 5, 18)


def test_parse_report_date_no_arg_returns_today():
    assert parse_report_date("/report") == date.today()


def test_parse_report_date_bad_format_raises():
    with pytest.raises(ValueError):
        parse_report_date("/report 18-05-2026")


def test_parse_report_date_not_a_report_command_returns_none():
    assert parse_report_date("/pause") is None
    assert parse_report_date("hello") is None


# ---------------------------------------------------------------------------
# cmd_report auth path (async, doesn't actually invoke subprocess)
# ---------------------------------------------------------------------------

def test_cmd_report_unauthorized_silent_no_subprocess(tmp_path):
    """Auth check happens before subprocess invocation. No daemon access."""
    reply = asyncio.run(cmd_report(
        "/report 2026-05-18", STRANGER, AUTHORIZED, project_root=tmp_path,
    ))
    assert reply is None


def test_cmd_report_bad_date_returns_error_no_subprocess(tmp_path):
    reply = asyncio.run(cmd_report(
        "/report not-a-date", OWNER, AUTHORIZED, project_root=tmp_path,
    ))
    assert reply is not None and "Invalid date" in reply


def test_cmd_report_not_a_report_command_returns_none(tmp_path):
    reply = asyncio.run(cmd_report(
        "/pause", OWNER, AUTHORIZED, project_root=tmp_path,
    ))
    assert reply is None
