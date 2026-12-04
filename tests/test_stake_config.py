"""Unit tests for src/stake_config.py."""

from __future__ import annotations

import json

import pytest

from src.stake_config import (
    DEFAULT_STAKE_EW_AUD,
    DEFAULT_STAKE_WIN_AUD,
    StakeConfig,
    StakeConfigSnapshot,
)


# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------

def test_defaults_match_m4_params(tmp_path):
    cfg = StakeConfig(path=tmp_path / "stake.json")
    assert cfg.get_stake_ew() == DEFAULT_STAKE_EW_AUD == 25.0
    assert cfg.get_stake_win() == DEFAULT_STAKE_WIN_AUD == 25.0
    assert cfg.is_paused() is False


def test_construction_with_missing_file_does_not_write(tmp_path):
    path = tmp_path / "stake.json"
    cfg = StakeConfig(path=path)
    # Reading only doesn't materialise the file.
    assert not path.exists()
    # But mutating does.
    cfg.set_stake_ew(30.0)
    assert path.exists()


# ---------------------------------------------------------------------------
# Set / pause / resume
# ---------------------------------------------------------------------------

def test_set_stake_ew_persists(tmp_path):
    path = tmp_path / "stake.json"
    cfg = StakeConfig(path=path)
    cfg.set_stake_ew(30.0)
    assert cfg.get_stake_ew() == 30.0
    # Reload from disk to confirm persistence.
    cfg2 = StakeConfig(path=path)
    assert cfg2.get_stake_ew() == 30.0
    # Win-only unaffected.
    assert cfg2.get_stake_win() == DEFAULT_STAKE_WIN_AUD


def test_set_stake_win_persists(tmp_path):
    path = tmp_path / "stake.json"
    cfg = StakeConfig(path=path)
    cfg.set_stake_win(20.0)
    cfg2 = StakeConfig(path=path)
    assert cfg2.get_stake_win() == 20.0
    assert cfg2.get_stake_ew() == DEFAULT_STAKE_EW_AUD


def test_set_stake_both_updates_both(tmp_path):
    cfg = StakeConfig(path=tmp_path / "stake.json")
    cfg.set_stake_both(50.0)
    assert cfg.get_stake_ew() == 50.0
    assert cfg.get_stake_win() == 50.0


def test_pause_and_resume_persist(tmp_path):
    path = tmp_path / "stake.json"
    cfg = StakeConfig(path=path)
    assert cfg.is_paused() is False
    cfg.pause()
    assert cfg.is_paused() is True
    # Persisted across instances.
    cfg2 = StakeConfig(path=path)
    assert cfg2.is_paused() is True
    cfg2.resume()
    cfg3 = StakeConfig(path=path)
    assert cfg3.is_paused() is False


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad", [0, -1, -0.01, "10", None])
def test_set_stake_ew_rejects_non_positive_or_non_numeric(tmp_path, bad):
    cfg = StakeConfig(path=tmp_path / "stake.json")
    with pytest.raises(ValueError):
        cfg.set_stake_ew(bad)
    # State unchanged on rejection.
    assert cfg.get_stake_ew() == DEFAULT_STAKE_EW_AUD


@pytest.mark.parametrize("bad", [0, -5, "10"])
def test_set_stake_win_rejects_invalid(tmp_path, bad):
    cfg = StakeConfig(path=tmp_path / "stake.json")
    with pytest.raises(ValueError):
        cfg.set_stake_win(bad)


@pytest.mark.parametrize("bad", [0, -1])
def test_set_stake_both_rejects_invalid(tmp_path, bad):
    cfg = StakeConfig(path=tmp_path / "stake.json")
    with pytest.raises(ValueError):
        cfg.set_stake_both(bad)


# ---------------------------------------------------------------------------
# Persistence resilience
# ---------------------------------------------------------------------------

def test_load_handles_corrupt_json(tmp_path):
    path = tmp_path / "stake.json"
    path.write_text("{this is not json")
    cfg = StakeConfig(path=path)
    # Corruption falls back to defaults rather than crashing.
    assert cfg.get_stake_ew() == DEFAULT_STAKE_EW_AUD
    assert cfg.get_stake_win() == DEFAULT_STAKE_WIN_AUD
    assert cfg.is_paused() is False


def test_load_handles_partial_json(tmp_path):
    """A file with only some fields uses defaults for the rest."""
    path = tmp_path / "stake.json"
    path.write_text(json.dumps({"paused": True}))
    cfg = StakeConfig(path=path)
    assert cfg.is_paused() is True
    assert cfg.get_stake_ew() == DEFAULT_STAKE_EW_AUD
    assert cfg.get_stake_win() == DEFAULT_STAKE_WIN_AUD


def test_atomic_write_leaves_no_tmp(tmp_path):
    path = tmp_path / "stake.json"
    cfg = StakeConfig(path=path)
    cfg.set_stake_ew(30.0)
    assert path.exists()
    assert not (tmp_path / "stake.json.tmp").exists()


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------

def test_snapshot_returns_immutable_view(tmp_path):
    cfg = StakeConfig(path=tmp_path / "stake.json")
    cfg.set_stake_ew(15.0)
    cfg.set_stake_win(20.0)
    cfg.pause()
    snap = cfg.snapshot()
    assert isinstance(snap, StakeConfigSnapshot)
    assert snap.stake_ew_aud == 15.0
    assert snap.stake_win_aud == 20.0
    assert snap.paused is True
    # Frozen dataclass — mutations rejected.
    with pytest.raises(Exception):
        snap.paused = False
