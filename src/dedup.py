"""
Persistent message-id deduplication for the Tipstrr listener.

Why: Telegram messages we've already evaluated must not be re-evaluated
on daemon restart. Without dedup, restarting mid-day re-runs
catchup_recent over the last 24h, producing duplicate CSV rows and
(in M4) duplicate real-money bets. The client flagged this as critical for
M4 sign-off.

Storage: data/processed_msg_ids.json containing a sorted list of
integer message IDs. Each save atomically writes a sibling .tmp file
then renames over the target so we never observe a half-written file
even on a process crash mid-write.

API: ProcessedIdStore exposes is_processed(msg_id) and mark(msg_id).
The listener and catchup loop check is_processed before calling
handle_tip and call mark in a finally clause so any encountered
message is dedup'd regardless of how the processing finished.

M3 simulation semantics: mark-in-finally means a tip whose handle_tip
raised unexpectedly will NOT be retried on restart. For M3 this is the
right tradeoff (we err toward not double-counting in CSV). For M4 live
betting we may want stricter "mark only after success" semantics so a
failed Win-leg placement can be retried; revisit before the M4 live key
is wired in.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

log = logging.getLogger("dedup")


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DEDUP_PATH = PROJECT_ROOT / "data" / "processed_msg_ids.json"


class ProcessedIdStore:
    """Persistent set of integer message IDs we've already evaluated."""

    def __init__(self, path: Path = DEFAULT_DEDUP_PATH) -> None:
        self.path = path
        self._ids: set[int] = self._load()

    def _load(self) -> set[int]:
        if not self.path.exists():
            return set()
        try:
            with self.path.open("r", encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            log.error(
                "dedup_load_failed | path=%s | error=%s — starting empty",
                self.path, e,
            )
            return set()
        try:
            return {int(i) for i in data.get("processed", [])}
        except (TypeError, ValueError) as e:
            log.error(
                "dedup_load_invalid | path=%s | error=%s — starting empty",
                self.path, e,
            )
            return set()

    def _save(self) -> None:
        """Atomic write: temp file + rename. Survives mid-write crashes."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        payload = {"processed": sorted(self._ids)}
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(payload, f)
        tmp.replace(self.path)

    def is_processed(self, msg_id: int) -> bool:
        return msg_id in self._ids

    def mark(self, msg_id: int) -> None:
        if msg_id in self._ids:
            return
        self._ids.add(msg_id)
        self._save()

    def __len__(self) -> int:
        return len(self._ids)
