"""
Daily report for the Tipstrr -> Betfair simulation pipeline.

Produces a formatted text summary of one UK racing date covering the
four contracted M3 metrics plus tipster breakdown, stake exposure, and
anomalies. Output is plain text suitable for direct paste into a client
milestone proof.

Reads:
  - data/decisions.csv   (rows filtered by race_date column)
  - logs/listener.log    (events filtered by their date= field)

Usage:
  python -m src.scripts.daily_report                  # yesterday UK
  python -m src.scripts.daily_report --date 2026-05-09

The default uses yesterday UK time (zoneinfo Europe/London, so BST/GMT
is handled automatically). Pass --date for any other day.
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
    _UK = ZoneInfo("Europe/London")
except ImportError:  # pragma: no cover
    _UK = timezone.utc


PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
CSV_PATH = PROJECT_ROOT / "data" / "decisions.csv"
LOG_PATH = PROJECT_ROOT / "logs" / "listener.log"


# ---------------------------------------------------------------------------
# Regex patterns
# ---------------------------------------------------------------------------

# tip_parsed and catchup_tip share the same field order. Tipster is
# bounded by the explicit ' | date=' delimiter rather than a character
# class so apostrophes / spaces / punctuation in tipster names parse
# correctly (e.g. "Fast Filly's Picks").
_TIP_PATTERN = re.compile(
    r"(?:tip_parsed|catchup_tip) \| event_id=(\w+) "
    r"\| msg_id=\d+ "
    r"\| tipster=(.+?) "
    r"\| date=(\d{4}-\d{2}-\d{2})"
)

# Decision lines emit tipster BEFORE event_id (preserved verbatim so the
# verifier's ' decision | tipster=' anchor still works).
_DECISION_PATTERN = re.compile(
    r" decision \| tipster=(.+?) \| event_id=(\w+) \| horse="
)

# Event-id-bearing anomalies. Filtered to target date by event_id presence
# in the tip set (only events for the target date get counted).
_ANOMALY_EVENT_PATTERNS = {
    "market_not_found":          re.compile(r"market_not_found \| event_id=(\w+)"),
    "runner_resolution_failed":  re.compile(r"runner_resolution_failed \| event_id=(\w+)"),
    "place_leg_skipped":         re.compile(r"place_leg_skipped \| event_id=(\w+)"),
}

_TRACEBACK_PATTERN = re.compile(r"Traceback \(most recent call last\)")


# ---------------------------------------------------------------------------
# Date helpers
# ---------------------------------------------------------------------------

def yesterday_uk() -> date:
    """Yesterday in UK time, accounting for BST/GMT."""
    return (datetime.now(_UK) - timedelta(days=1)).date()


# ---------------------------------------------------------------------------
# Log parsing
# ---------------------------------------------------------------------------

def parse_logs_for_date(log_text: str, target_date: date) -> dict:
    """
    Extract per-event_id metrics from log lines for `target_date`.

    Returns:
      tips_received:        int — distinct event_ids parsed for the date
      tips_with_decision:   int — event_ids that produced >=1 decision line
      tipster_tips:         dict[tipster, count]
      anomalies:            dict[anomaly_type, count]

    Anomalies that carry an event_id are filtered to the target date;
    parse failures and tracebacks are counted globally because they have
    no date anchor in the log.
    """
    target_str = target_date.isoformat()

    # Collect event_ids and tipsters for this date
    tip_event_ids: dict[str, str] = {}
    for match in _TIP_PATTERN.finditer(log_text):
        event_id = match.group(1)
        tipster = match.group(2).strip()
        log_date = match.group(3)
        if log_date == target_str:
            tip_event_ids[event_id] = tipster

    # Decisions whose event_id is in our tip set
    decision_event_ids: set[str] = set()
    for match in _DECISION_PATTERN.finditer(log_text):
        event_id = match.group(2)
        if event_id in tip_event_ids:
            decision_event_ids.add(event_id)

    tipster_tips = Counter(tip_event_ids.values())

    anomalies = {
        "parse_failures": (
            log_text.count("| parse_failed |")
            + log_text.count("| catchup_parse_failed |")
        ),
        "market_not_found": 0,
        "runner_resolution_failed": 0,
        "place_leg_skipped": 0,
        "watcher_errors": (
            log_text.count("watcher_poll_failed")
            + log_text.count("match_watcher_iteration_failed")
        ),
        "tracebacks": len(_TRACEBACK_PATTERN.findall(log_text)),
    }

    for kind, pattern in _ANOMALY_EVENT_PATTERNS.items():
        for match in pattern.finditer(log_text):
            if match.group(1) in tip_event_ids:
                anomalies[kind] += 1

    return {
        "tips_received": len(tip_event_ids),
        "tips_with_decision": len(decision_event_ids),
        "tipster_tips": dict(tipster_tips),
        "anomalies": anomalies,
    }


# ---------------------------------------------------------------------------
# CSV parsing
# ---------------------------------------------------------------------------

def parse_csv_for_date(csv_text: str, target_date: date) -> dict:
    """
    Aggregate metrics from CSV rows whose race_date == target_date.

    Returns:
      rows:                int   — count of CSV rows for the date
      match_status:        Counter (with '(unclassified)' bucket)
      tipster_decisions:   Counter
      stake_total:         float — sum of stake_aud across rows
    """
    target_str = target_date.isoformat()
    reader = csv.DictReader(csv_text.splitlines())
    rows = [row for row in reader if row.get("race_date") == target_str]

    if not rows:
        return {
            "rows": 0,
            "match_status": Counter(),
            "tipster_decisions": Counter(),
            "stake_total": 0.0,
        }

    match_status = Counter(
        row["match_status"] or "(unclassified)" for row in rows
    )
    tipster_decisions = Counter(row["tipster"] for row in rows)
    stake_total = 0.0
    for row in rows:
        try:
            stake_total += float(row["stake_aud"])
        except (TypeError, ValueError):
            continue

    return {
        "rows": len(rows),
        "match_status": match_status,
        "tipster_decisions": tipster_decisions,
        "stake_total": stake_total,
    }


# ---------------------------------------------------------------------------
# Formatters
# ---------------------------------------------------------------------------

def format_hit_rate(num: int, denom: int) -> str:
    """Render a num/denom ratio with percentage. Returns 'n/a' on zero
    denominator to avoid a misleading 0% on empty data."""
    if denom == 0:
        return "n/a"
    pct = num / denom * 100
    return f"{num}/{denom} ({pct:.1f}%)"


def format_distribution(counts: Counter, total: int) -> list[str]:
    """Render the four match phases in a fixed order with counts and
    percentages. Fixed order so the report is readable even when one
    phase is absent. Returns a single '(no data)' line on zero total."""
    if total == 0:
        return ["    (no data)"]
    order = ["MATCHED_PREPLAY", "MATCHED_IN_PLAY", "NEVER_MATCHED", "(unclassified)"]
    lines = []
    for key in order:
        n = counts.get(key, 0)
        pct = n / total * 100
        lines.append(f"    {key:20s}  {n:4d}  ({pct:5.1f}%)")
    return lines


def format_report(target_date: date, log_metrics: dict, csv_metrics: dict) -> str:
    """Assemble the full report text for one date. Pure function over the
    parsed metrics so it's trivially testable / re-usable."""
    lines: list[str] = []

    lines.append("=" * 72)
    lines.append(
        f"  TIPSTRR -> BETFAIR DAILY REPORT — {target_date.isoformat()} (UK)"
    )
    lines.append("=" * 72)
    lines.append("")

    # ----- Contracted metrics -----
    lines.append("CONTRACTED METRICS")
    lines.append(f"  Tips received:           {log_metrics['tips_received']}")
    lines.append(f"  Decisions logged:        {csv_metrics['rows']}")
    lines.append(
        f"  Rule hit rate:           "
        f"{format_hit_rate(log_metrics['tips_with_decision'], log_metrics['tips_received'])}"
    )
    lines.append("")
    lines.append("  Pre-race vs in-play breakdown:")
    lines.extend(format_distribution(csv_metrics["match_status"], csv_metrics["rows"]))
    lines.append("")

    # ----- Tipster breakdown -----
    lines.append("TIPSTER BREAKDOWN")
    if log_metrics["tipster_tips"]:
        lines.append(f"  {'Tipster':30s}  {'Tips':>5s}  {'Decisions':>9s}  {'Hit rate':>10s}")
        sorted_tipsters = sorted(
            log_metrics["tipster_tips"].items(),
            key=lambda kv: (-kv[1], kv[0]),
        )
        for tipster, tip_count in sorted_tipsters:
            decisions = csv_metrics["tipster_decisions"].get(tipster, 0)
            hr = format_hit_rate(decisions, tip_count) if tip_count else "n/a"
            lines.append(f"  {tipster:30s}  {tip_count:5d}  {decisions:9d}  {hr:>10s}")
    else:
        lines.append("  (no tips for this date)")
    lines.append("")

    # ----- Stake exposure -----
    lines.append("STAKE EXPOSURE")
    lines.append(f"  Total: AUD {csv_metrics['stake_total']:.2f}")
    lines.append("")

    # ----- Anomalies -----
    lines.append("ANOMALIES")
    a = log_metrics["anomalies"]
    rows_to_print = [
        ("Parse failures",          "parse_failures"),
        ("Market not found",        "market_not_found"),
        ("Runner not found",        "runner_resolution_failed"),
        ("Place leg degradations",  "place_leg_skipped"),
        ("Watcher errors",          "watcher_errors"),
        ("Unhandled exceptions",    "tracebacks"),
    ]
    any_anomalies = False
    for label, key in rows_to_print:
        n = a.get(key, 0)
        lines.append(f"  {label + ':':28s}  {n}")
        if n > 0:
            any_anomalies = True
    lines.append("")
    if not any_anomalies:
        lines.append("  No anomalies detected.")
    else:
        lines.append("  Investigate via logs/listener.log (grep by event_id for full context).")
    lines.append("")
    lines.append("=" * 72)

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(
        description="Daily Tipstrr -> Betfair report for one UK racing date.",
    )
    ap.add_argument(
        "--date",
        type=str,
        default=None,
        help="Target UK racing date (YYYY-MM-DD). Defaults to yesterday UK.",
    )
    args = ap.parse_args()

    if args.date:
        try:
            target = date.fromisoformat(args.date)
        except ValueError:
            print(f"ERROR: Invalid date format: {args.date}. Expected YYYY-MM-DD.", file=sys.stderr)
            return 1
    else:
        target = yesterday_uk()

    if not LOG_PATH.exists():
        print(f"ERROR: {LOG_PATH} not found. Run a soak first.", file=sys.stderr)
        return 1
    if not CSV_PATH.exists():
        print(f"ERROR: {CSV_PATH} not found. Run a soak first.", file=sys.stderr)
        return 1

    log_text = LOG_PATH.read_text(encoding="utf-8")
    csv_text = CSV_PATH.read_text(encoding="utf-8")

    log_metrics = parse_logs_for_date(log_text, target)
    csv_metrics = parse_csv_for_date(csv_text, target)

    print(format_report(target, log_metrics, csv_metrics))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
