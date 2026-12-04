"""One-shot migration: add match_status and classified_at_utc columns to
existing decisions.csv rows.

Run once when upgrading from M3-1.x schema (16 columns) to M3-2.x schema
(18 columns, adds the classifier columns). Idempotent.

After M3-2.1 lands, log_decision writes 18-column rows. This script
ensures the existing CSV header and rows match the new schema so the
next daemon append doesn't produce ragged rows on top of a 16-column
header.

Legacy rows (M2 era and M3-1 era) get match_status="" and
classified_at_utc="" — we can't retroactively classify those bets
without historical price data, and the racing has long since concluded.

Usage:
    python -m src.scripts.migrate_decisions_csv_classifier
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path

from src.odds_gate import DECISIONS_CSV, DECISION_FIELDS


def migrate(csv_path: Path = DECISIONS_CSV) -> int:
    """Migrate decisions CSV to M3-2.x schema. Returns rows migrated (0 = no-op)."""
    if not csv_path.exists():
        print(f"No CSV at {csv_path} — nothing to migrate.")
        return 0

    with csv_path.open("r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    if not rows:
        print(f"Empty CSV at {csv_path} — nothing to migrate.")
        return 0

    if "match_status" in rows[0] and "classified_at_utc" in rows[0]:
        print(f"Already migrated ({len(rows)} rows already have classifier columns).")
        return 0

    migrated = [
        {**row, "match_status": "", "classified_at_utc": ""}
        for row in rows
    ]

    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=DECISION_FIELDS)
        writer.writeheader()
        writer.writerows(migrated)

    print(
        f"Migrated {len(migrated)} rows: match_status='', classified_at_utc=''."
    )
    return len(migrated)


if __name__ == "__main__":
    sys.exit(0 if migrate() >= 0 else 1)
