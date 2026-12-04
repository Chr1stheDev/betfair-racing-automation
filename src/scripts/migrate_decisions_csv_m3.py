"""One-shot migration: add bet_type=WIN column to all existing decisions.csv rows.

Run once when upgrading from M2 schema (15 columns) to M3 schema (16 columns,
adds bet_type). Idempotent: re-running on a migrated CSV is a no-op.

After M3-1.3 lands, log_decision writes 16-column rows. This script ensures
the existing M2 CSV header and rows match the new schema so DictReader can
parse them uniformly and so the next daemon append doesn't produce ragged
rows on top of a 15-column header.

Usage:
    python -m src.scripts.migrate_decisions_csv_m3
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path

from src.odds_gate import (
    BET_TYPE_WIN,
    DECISION_FIELDS,
    DECISIONS_CSV,
)


def migrate(csv_path: Path = DECISIONS_CSV) -> int:
    """Migrate the decisions CSV to M3 schema. Returns rows migrated (0 = no-op)."""
    if not csv_path.exists():
        print(f"No CSV at {csv_path} — nothing to migrate.")
        return 0

    with csv_path.open("r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    if not rows:
        print(f"Empty CSV at {csv_path} — nothing to migrate.")
        return 0

    if "bet_type" in rows[0] and rows[0].get("bet_type"):
        print(f"Already migrated ({len(rows)} rows already have bet_type).")
        return 0

    # M2 had no each-way support, so every legacy row is a straight Win bet.
    migrated = [{**row, "bet_type": BET_TYPE_WIN} for row in rows]

    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=DECISION_FIELDS)
        writer.writeheader()
        writer.writerows(migrated)

    print(f"Migrated {len(migrated)} rows: bet_type=WIN added.")
    return len(migrated)


if __name__ == "__main__":
    sys.exit(0 if migrate() >= 0 else 1)
