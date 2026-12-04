"""
Mutable stake and pause configuration for the daemon.

JSON-backed at config/stake.json. A single StakeConfig instance is
created in main() and shared by reference across:
  - the listener (reads stake + pause on every tip)
  - the pending retry task (reads stake + pause on every retry cycle)
  - the admin bot (writes via set_stake_* / pause / resume)

All mutations write through to disk atomically via .tmp + replace so
admin-bot changes survive a daemon restart. Reads are pure in-memory
attribute access; the file is only touched on mutation or instance
construction.

Defaults if config/stake.json is missing or malformed:
  - stake_ew_aud  = 25.0  (M4 param 1)
  - stake_win_aud = 25.0  (M4 param 2)
  - paused        = False
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path


log = logging.getLogger("stake_config")


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "stake.json"

DEFAULT_STAKE_EW_AUD = 25.0
DEFAULT_STAKE_WIN_AUD = 25.0


@dataclass(frozen=True)
class StakeConfigSnapshot:
    """Immutable view of current config. Returned by StakeConfig.snapshot()
    for callers that want a point-in-time read (e.g. /status command)."""
    stake_ew_aud: float
    stake_win_aud: float
    paused: bool


class StakeConfig:
    """JSON-backed stake and pause config. Single shared instance per
    daemon. All public methods are sync; mutations write through to
    disk via atomic .tmp + replace. Race-free under asyncio because
    every read-modify-write contains no await boundary."""

    def __init__(self, path: Path = DEFAULT_CONFIG_PATH) -> None:
        self._path = path
        loaded = self._load()
        self._stake_ew_aud: float = float(loaded.get("stake_ew_aud", DEFAULT_STAKE_EW_AUD))
        self._stake_win_aud: float = float(loaded.get("stake_win_aud", DEFAULT_STAKE_WIN_AUD))
        self._paused: bool = bool(loaded.get("paused", False))

    def _load(self) -> dict:
        if not self._path.exists():
            return {}
        try:
            with self._path.open("r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            log.error("stake_config_load_failed | path=%s | error=%s", self._path, e)
            return {}

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        payload = {
            "stake_ew_aud": self._stake_ew_aud,
            "stake_win_aud": self._stake_win_aud,
            "paused": self._paused,
        }
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, sort_keys=True)
        tmp.replace(self._path)

    # --- Reads -------------------------------------------------------

    def get_stake_ew(self) -> float:
        return self._stake_ew_aud

    def get_stake_win(self) -> float:
        return self._stake_win_aud

    def is_paused(self) -> bool:
        return self._paused

    def snapshot(self) -> StakeConfigSnapshot:
        return StakeConfigSnapshot(
            stake_ew_aud=self._stake_ew_aud,
            stake_win_aud=self._stake_win_aud,
            paused=self._paused,
        )

    # --- Mutations (invoked by the admin bot) ------------------------

    def set_stake_ew(self, value: float) -> None:
        if not isinstance(value, (int, float)) or value <= 0:
            raise ValueError(f"stake_ew_aud must be a positive number: {value!r}")
        self._stake_ew_aud = float(value)
        self._save()
        log.info("stake_config_set_stake_ew | value=%.2f", value)

    def set_stake_win(self, value: float) -> None:
        if not isinstance(value, (int, float)) or value <= 0:
            raise ValueError(f"stake_win_aud must be a positive number: {value!r}")
        self._stake_win_aud = float(value)
        self._save()
        log.info("stake_config_set_stake_win | value=%.2f", value)

    def set_stake_both(self, value: float) -> None:
        if not isinstance(value, (int, float)) or value <= 0:
            raise ValueError(f"stake must be a positive number: {value!r}")
        self._stake_ew_aud = float(value)
        self._stake_win_aud = float(value)
        self._save()
        log.info("stake_config_set_stake_both | value=%.2f", value)

    def pause(self) -> None:
        self._paused = True
        self._save()
        log.info("stake_config_paused")

    def resume(self) -> None:
        self._paused = False
        self._save()
        log.info("stake_config_resumed")
