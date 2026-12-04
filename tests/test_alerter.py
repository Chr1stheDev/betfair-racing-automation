"""Unit tests for src/alerter.py.

Mocks asyncio.get_running_loop and the Telethon bot client so tests
run without an actual event loop or network. Covers throttle logic
across multiple categories and time windows, dispatch behavior, and
exception isolation in _send.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

import src.alerter as alerter_module
from src.alerter import DEFAULT_THROTTLE_SECONDS, Alerter


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_alerter(
    monkeypatch,
    recipients=(100, 200),
    throttle_seconds=3600,
    inject_loop=True,
):
    """Build an Alerter with a fake loop installed via monkeypatch."""
    fake_loop = MagicMock()
    if inject_loop:
        monkeypatch.setattr(
            alerter_module.asyncio, "get_running_loop", lambda: fake_loop,
        )
    else:
        def raise_runtime():
            raise RuntimeError("no running event loop")
        monkeypatch.setattr(
            alerter_module.asyncio, "get_running_loop", raise_runtime,
        )
    bot = MagicMock()
    alerter = Alerter(
        bot_client=bot,
        recipients=recipients,
        throttle_seconds=throttle_seconds,
    )
    return alerter, fake_loop, bot


# ---------------------------------------------------------------------------
# Notify happy path
# ---------------------------------------------------------------------------

def test_first_notify_returns_true_and_schedules_tasks(monkeypatch):
    alerter, fake_loop, _ = _make_alerter(monkeypatch, recipients=(100, 200))
    assert alerter.notify(category="placement_critical", text="boom") is True
    assert fake_loop.create_task.call_count == 2


def test_notify_with_single_recipient_schedules_one_task(monkeypatch):
    alerter, fake_loop, _ = _make_alerter(monkeypatch, recipients=(42,))
    alerter.notify(category="placement_critical", text="x")
    assert fake_loop.create_task.call_count == 1


# ---------------------------------------------------------------------------
# Throttle behavior
# ---------------------------------------------------------------------------

def test_notify_within_throttle_window_returns_false(monkeypatch):
    alerter, fake_loop, _ = _make_alerter(monkeypatch)
    assert alerter.notify("placement_critical", "first") is True
    fake_loop.create_task.reset_mock()
    assert alerter.notify("placement_critical", "second") is False
    assert fake_loop.create_task.call_count == 0


def test_different_categories_throttled_independently(monkeypatch):
    alerter, fake_loop, _ = _make_alerter(monkeypatch)
    assert alerter.notify("cat_a", "x") is True
    assert alerter.notify("cat_b", "y") is True
    assert alerter.notify("cat_a", "z") is False  # cat_a still throttled
    assert alerter.notify("cat_b", "w") is False  # cat_b still throttled


def test_notify_after_throttle_window_returns_true(monkeypatch):
    alerter, fake_loop, _ = _make_alerter(monkeypatch, throttle_seconds=1)
    assert alerter.notify("cat", "first") is True
    time.sleep(1.1)
    assert alerter.notify("cat", "second") is True


def test_throttle_updates_before_scheduling(monkeypatch):
    """A tight loop firing notify() twice in quick succession must not
    schedule both — only the first. Defense against a runaway error path
    that re-enters notify() before the first send completes."""
    alerter, fake_loop, _ = _make_alerter(monkeypatch)
    alerter.notify("cat", "1")
    alerter.notify("cat", "2")
    alerter.notify("cat", "3")
    # Only the first call should have scheduled tasks.
    assert fake_loop.create_task.call_count == len(alerter._recipients)


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------

def test_notify_no_event_loop_returns_false(monkeypatch):
    alerter, _, _ = _make_alerter(monkeypatch, inject_loop=False)
    assert alerter.notify("cat", "x") is False


def test_notify_no_event_loop_does_not_consume_throttle(monkeypatch):
    """If we never scheduled the send, the throttle shouldn\'t lock the
    category out — that would mean we miss the next alert too."""
    alerter, _, _ = _make_alerter(monkeypatch, inject_loop=False)
    alerter.notify("cat", "x")  # returns False
    # Re-inject the loop; next notify should succeed.
    fake_loop = MagicMock()
    monkeypatch.setattr(
        alerter_module.asyncio, "get_running_loop", lambda: fake_loop,
    )
    assert alerter.notify("cat", "y") is True


def test_notify_empty_recipients_returns_false(monkeypatch):
    alerter, fake_loop, _ = _make_alerter(monkeypatch, recipients=())
    assert alerter.notify("cat", "x") is False
    assert fake_loop.create_task.call_count == 0


def test_default_throttle_is_one_hour():
    assert DEFAULT_THROTTLE_SECONDS == 3600


# ---------------------------------------------------------------------------
# _send (the async send coroutine itself)
# ---------------------------------------------------------------------------

def test_send_calls_bot_send_message(monkeypatch):
    alerter, _, bot = _make_alerter(monkeypatch)
    bot.send_message = AsyncMock()
    asyncio.run(alerter._send("cat", 42, "hello"))
    bot.send_message.assert_called_once_with(42, "hello")


def test_send_swallows_exception_no_raise(monkeypatch):
    alerter, _, bot = _make_alerter(monkeypatch)
    bot.send_message = AsyncMock(side_effect=RuntimeError("network down"))
    # Must not raise.
    asyncio.run(alerter._send("cat", 42, "hello"))
