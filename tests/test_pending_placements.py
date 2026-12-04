"""Unit tests for src/pending_placements.py.

Covers serialization round-trip, race-off detection, state CRUD with
JSON persistence, idempotent add, atomic write semantics, and poll_once
behavior for the three pending reasons + race-off expiry.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.parser import Tip
from src.stake_config import StakeConfig
from src.pending_placements import (
    PendingEntry,
    PendingPlacementsState,
    PendingReason,
    compute_race_off_utc,
    deserialize_tip,
    is_race_off_passed,
    poll_once,
    serialize_tip,
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

def _make_tip(
    horse: str = "Test Horse",
    race_date: date | None = None,
    race_time: str = "15:30",
    is_each_way: bool = True,
) -> Tip:
    return Tip(
        tipster="TestTipster",
        race_date=race_date or date(2026, 6, 15),
        race_time=race_time,
        track="Lingfield",
        horse=horse,
        stake_units=1,
        stake_total=1,
        advised_odds=5.0,
        bookmaker="Bet365",
        raw_text="NEW TIP ALERT\n...",
        is_each_way=is_each_way,
    )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# PendingReason enum
# ---------------------------------------------------------------------------

def test_pending_reason_values_are_log_markers():
    assert PendingReason.WIN_MARKET_NOT_BSP_ELIGIBLE.value == "win_market_not_bsp_eligible"
    assert PendingReason.PLACE_MARKET_NOT_FOUND.value == "place_market_not_found"
    assert PendingReason.PLACE_MARKET_NOT_BSP_ELIGIBLE.value == "place_market_not_bsp_eligible"


# ---------------------------------------------------------------------------
# Tip (de)serialization
# ---------------------------------------------------------------------------

def test_serialize_tip_makes_json_safe_dict():
    tip = _make_tip(race_date=date(2026, 5, 18))
    d = serialize_tip(tip)
    # race_date must be ISO string, not a date instance.
    assert d["race_date"] == "2026-05-18"
    # json.dumps must succeed without a custom encoder.
    json.dumps(d)


def test_deserialize_tip_round_trips():
    original = _make_tip(horse="Inside Story", race_date=date(2026, 5, 12), race_time="16:15")
    recovered = deserialize_tip(serialize_tip(original))
    assert recovered == original


# ---------------------------------------------------------------------------
# Race-off computation
# ---------------------------------------------------------------------------

def test_compute_race_off_utc_summer_bst():
    # Mid-June: BST is UTC+1. 15:30 BST = 14:30 UTC.
    tip = _make_tip(race_date=date(2026, 6, 15), race_time="15:30")
    out = compute_race_off_utc(tip)
    parsed = datetime.fromisoformat(out)
    assert parsed.astimezone(timezone.utc).hour == 14
    assert parsed.astimezone(timezone.utc).minute == 30


def test_compute_race_off_utc_winter_gmt():
    # Mid-January: GMT is UTC+0. 15:30 GMT = 15:30 UTC.
    tip = _make_tip(race_date=date(2026, 1, 15), race_time="15:30")
    out = compute_race_off_utc(tip)
    parsed = datetime.fromisoformat(out)
    assert parsed.astimezone(timezone.utc).hour == 15
    assert parsed.astimezone(timezone.utc).minute == 30


# ---------------------------------------------------------------------------
# is_race_off_passed
# ---------------------------------------------------------------------------

def _entry_with_race_off(race_off_dt: datetime) -> PendingEntry:
    return PendingEntry(
        event_id="evt1",
        tip=serialize_tip(_make_tip()),
        race_off_utc=race_off_dt.isoformat(),
        registered_at_utc=_now_iso(),
        last_attempt_at_utc=_now_iso(),
        attempts=1,
        last_reason=PendingReason.PLACE_MARKET_NOT_FOUND.value,
    )


def test_is_race_off_passed_true_when_past_buffer():
    past = datetime.now(timezone.utc) - timedelta(minutes=10)
    entry = _entry_with_race_off(past)
    assert is_race_off_passed(entry, buffer_seconds=60) is True


def test_is_race_off_passed_false_when_before():
    future = datetime.now(timezone.utc) + timedelta(minutes=10)
    entry = _entry_with_race_off(future)
    assert is_race_off_passed(entry, buffer_seconds=60) is False


def test_is_race_off_passed_respects_buffer():
    # Race off was 30s ago. With a 60s buffer, we're still in grace period.
    just_past = datetime.now(timezone.utc) - timedelta(seconds=30)
    entry = _entry_with_race_off(just_past)
    assert is_race_off_passed(entry, buffer_seconds=60) is False


def test_is_race_off_passed_malformed_returns_true():
    entry = PendingEntry(
        event_id="evt1", tip={},
        race_off_utc="not-a-date",
        registered_at_utc=_now_iso(),
        last_attempt_at_utc=_now_iso(),
        attempts=1, last_reason="x",
    )
    # Malformed timestamps expire immediately so we don't spin forever.
    assert is_race_off_passed(entry, buffer_seconds=60) is True


# ---------------------------------------------------------------------------
# PendingPlacementsState: CRUD + persistence
# ---------------------------------------------------------------------------

def test_state_starts_empty(tmp_path):
    state = PendingPlacementsState(path=tmp_path / "pending.json")
    assert len(state) == 0
    assert state.snapshot() == []


def test_state_add_new_returns_true(tmp_path):
    state = PendingPlacementsState(path=tmp_path / "pending.json")
    added = state.add("evt1", _make_tip(), PendingReason.PLACE_MARKET_NOT_FOUND, _now_iso())
    assert added is True
    assert len(state) == 1
    assert "evt1" in state


def test_state_add_duplicate_returns_false_and_updates(tmp_path):
    state = PendingPlacementsState(path=tmp_path / "pending.json")
    state.add("evt1", _make_tip(), PendingReason.PLACE_MARKET_NOT_FOUND, _now_iso())
    second = state.add(
        "evt1", _make_tip(), PendingReason.PLACE_MARKET_NOT_BSP_ELIGIBLE, _now_iso(),
    )
    assert second is False
    assert len(state) == 1
    snap = state.snapshot()
    assert snap[0].last_reason == "place_market_not_bsp_eligible"
    assert snap[0].attempts == 2


def test_state_remove_existing_returns_true(tmp_path):
    state = PendingPlacementsState(path=tmp_path / "pending.json")
    state.add("evt1", _make_tip(), PendingReason.PLACE_MARKET_NOT_FOUND, _now_iso())
    assert state.remove("evt1") is True
    assert len(state) == 0


def test_state_remove_missing_returns_false(tmp_path):
    state = PendingPlacementsState(path=tmp_path / "pending.json")
    assert state.remove("nope") is False


def test_state_update_attempt_bumps_count(tmp_path):
    state = PendingPlacementsState(path=tmp_path / "pending.json")
    state.add("evt1", _make_tip(), PendingReason.PLACE_MARKET_NOT_FOUND, _now_iso())
    state.update_attempt("evt1", PendingReason.PLACE_MARKET_NOT_FOUND, _now_iso())
    state.update_attempt("evt1", PendingReason.PLACE_MARKET_NOT_FOUND, _now_iso())
    snap = state.snapshot()
    assert snap[0].attempts == 3


def test_state_update_attempt_missing_is_noop(tmp_path):
    state = PendingPlacementsState(path=tmp_path / "pending.json")
    state.update_attempt("nope", PendingReason.PLACE_MARKET_NOT_FOUND, _now_iso())
    assert len(state) == 0


def test_state_persists_across_instances(tmp_path):
    path = tmp_path / "pending.json"
    s1 = PendingPlacementsState(path=path)
    s1.add("evt1", _make_tip(horse="A"), PendingReason.PLACE_MARKET_NOT_FOUND, _now_iso())
    s1.add("evt2", _make_tip(horse="B"), PendingReason.WIN_MARKET_NOT_BSP_ELIGIBLE, _now_iso())

    s2 = PendingPlacementsState(path=path)
    assert len(s2) == 2
    assert "evt1" in s2 and "evt2" in s2


def test_state_atomic_write_leaves_no_tmp(tmp_path):
    path = tmp_path / "pending.json"
    state = PendingPlacementsState(path=path)
    state.add("evt1", _make_tip(), PendingReason.PLACE_MARKET_NOT_FOUND, _now_iso())
    # .tmp must be renamed away, not left lying around.
    assert not (tmp_path / "pending.json.tmp").exists()
    assert path.exists()


def test_state_snapshot_is_defensive_copy(tmp_path):
    state = PendingPlacementsState(path=tmp_path / "pending.json")
    state.add("evt1", _make_tip(), PendingReason.PLACE_MARKET_NOT_FOUND, _now_iso())
    snap = state.snapshot()
    snap[0].attempts = 999
    fresh = state.snapshot()
    # Mutating snapshot must not bleed back into the state.
    assert fresh[0].attempts == 1


def test_state_load_handles_corrupt_json(tmp_path):
    path = tmp_path / "pending.json"
    path.write_text("{this is not valid json")
    state = PendingPlacementsState(path=path)
    # Corruption must not crash the daemon; we start empty and overwrite.
    assert len(state) == 0


# ---------------------------------------------------------------------------
# poll_once
# ---------------------------------------------------------------------------

def test_poll_once_empty_state_returns_zeros(tmp_path):
    state = PendingPlacementsState(path=tmp_path / "pending.json")
    stats = poll_once(
        client=object(), session=object(), stake_config=StakeConfig(path=tmp_path / "stake.json"),
        pending_state=state, watcher_state=None,
        race_off_buffer_seconds=60,
    )
    assert stats == {"pending": 0, "retried": 0, "placed": 0, "expired": 0, "errors": 0}


def test_poll_once_race_off_passed_removes_entry(tmp_path):
    state = PendingPlacementsState(path=tmp_path / "pending.json")
    # Tip with a race time long in the past.
    past_tip = _make_tip(race_date=date(2026, 1, 1), race_time="12:00")
    state.add("evt1", past_tip, PendingReason.PLACE_MARKET_NOT_FOUND, _now_iso())

    with patch("src.orchestrator.try_place_tip") as mock_try:
        stats = poll_once(
            client=object(), session=object(), stake_config=StakeConfig(path=tmp_path / "stake.json"),
            pending_state=state, watcher_state=None,
            race_off_buffer_seconds=60,
        )

    # try_place_tip is NOT called on race-off entries.
    mock_try.assert_not_called()
    assert stats["expired"] == 1
    assert stats["placed"] == 0
    assert len(state) == 0


def test_poll_once_successful_retry_removes_entry(tmp_path):
    state = PendingPlacementsState(path=tmp_path / "pending.json")
    # Future race time so not race-off-expired.
    future = datetime.now(timezone.utc) + timedelta(hours=2)
    tip = _make_tip(race_date=future.date(), race_time=f"{future.hour:02d}:{future.minute:02d}")
    state.add("evt1", tip, PendingReason.PLACE_MARKET_NOT_FOUND, _now_iso())

    fake_record = SimpleNamespace(market_id="1.234", selection_id=567)
    with patch("src.orchestrator.try_place_tip", return_value=([fake_record], None)):
        stats = poll_once(
            client=object(), session=object(), stake_config=StakeConfig(path=tmp_path / "stake.json"),
            pending_state=state, watcher_state=None,
            race_off_buffer_seconds=60,
        )

    assert stats["placed"] == 1
    assert stats["retried"] == 1
    assert len(state) == 0


def test_poll_once_still_pending_bumps_attempts(tmp_path):
    state = PendingPlacementsState(path=tmp_path / "pending.json")
    future = datetime.now(timezone.utc) + timedelta(hours=2)
    tip = _make_tip(race_date=future.date(), race_time=f"{future.hour:02d}:{future.minute:02d}")
    state.add("evt1", tip, PendingReason.PLACE_MARKET_NOT_FOUND, _now_iso())

    with patch(
        "src.orchestrator.try_place_tip",
        return_value=([], PendingReason.PLACE_MARKET_NOT_FOUND),
    ):
        stats = poll_once(
            client=object(), session=object(), stake_config=StakeConfig(path=tmp_path / "stake.json"),
            pending_state=state, watcher_state=None,
            race_off_buffer_seconds=60,
        )

    assert stats["placed"] == 0
    assert stats["retried"] == 1
    assert len(state) == 1
    snap = state.snapshot()
    assert snap[0].attempts == 2  # bumped from 1


def test_poll_once_reason_can_change_between_retries(tmp_path):
    """Place market opens but turns out non-BSP — reason shifts."""
    state = PendingPlacementsState(path=tmp_path / "pending.json")
    future = datetime.now(timezone.utc) + timedelta(hours=2)
    tip = _make_tip(race_date=future.date(), race_time=f"{future.hour:02d}:{future.minute:02d}")
    state.add("evt1", tip, PendingReason.PLACE_MARKET_NOT_FOUND, _now_iso())

    with patch(
        "src.orchestrator.try_place_tip",
        return_value=([], PendingReason.PLACE_MARKET_NOT_BSP_ELIGIBLE),
    ):
        poll_once(
            client=object(), session=object(), stake_config=StakeConfig(path=tmp_path / "stake.json"),
            pending_state=state, watcher_state=None,
            race_off_buffer_seconds=60,
        )

    snap = state.snapshot()
    assert snap[0].last_reason == "place_market_not_bsp_eligible"


def test_poll_once_paused_skips_iteration(tmp_path):
    """When stake_config.is_paused() is True, poll_once must not call
    try_place_tip at all. Pending entries remain in state; race-off
    expiry resumes on the next unpaused tick."""
    state = PendingPlacementsState(path=tmp_path / "pending.json")
    future = datetime.now(timezone.utc) + timedelta(hours=2)
    tip = _make_tip(
        race_date=future.date(),
        race_time=f"{future.hour:02d}:{future.minute:02d}",
    )
    state.add("evt1", tip, PendingReason.PLACE_MARKET_NOT_FOUND, _now_iso())

    paused = StakeConfig(path=tmp_path / "stake.json")
    paused.pause()

    with patch("src.orchestrator.try_place_tip") as mock_try:
        stats = poll_once(
            client=object(), session=object(),
            stake_config=paused,
            pending_state=state, watcher_state=None,
            race_off_buffer_seconds=60,
        )

    mock_try.assert_not_called()
    assert stats["retried"] == 0
    assert stats["placed"] == 0
    assert stats["expired"] == 0
    assert stats["pending"] == 1
    assert "evt1" in state


def test_poll_once_unhandled_exception_isolated(tmp_path):
    """A try_place_tip exception on one entry must not crash the loop or
    pull the entry from state."""
    state = PendingPlacementsState(path=tmp_path / "pending.json")
    future = datetime.now(timezone.utc) + timedelta(hours=2)
    tip_a = _make_tip(horse="A", race_date=future.date(), race_time=f"{future.hour:02d}:{future.minute:02d}")
    tip_b = _make_tip(horse="B", race_date=future.date(), race_time=f"{future.hour:02d}:{future.minute:02d}")
    state.add("evt_a", tip_a, PendingReason.PLACE_MARKET_NOT_FOUND, _now_iso())
    state.add("evt_b", tip_b, PendingReason.PLACE_MARKET_NOT_FOUND, _now_iso())

    def flaky_try_place(tip, *args, **kwargs):
        if tip.horse == "A":
            raise RuntimeError("Betfair hiccup")
        return ([], None)

    with patch("src.orchestrator.try_place_tip", side_effect=flaky_try_place):
        stats = poll_once(
            client=object(), session=object(), stake_config=StakeConfig(path=tmp_path / "stake.json"),
            pending_state=state, watcher_state=None,
            race_off_buffer_seconds=60,
        )

    assert stats["errors"] == 1
    assert stats["placed"] == 1
    # evt_a stays pending after exception; evt_b removed after success.
    assert "evt_a" in state
    assert "evt_b" not in state
