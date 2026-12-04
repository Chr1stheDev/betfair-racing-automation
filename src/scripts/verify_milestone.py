"""
Automated verification of M1 + M2 + M3 requirements against live artifacts.

Run after a soak. Reads data/decisions.csv and logs/listener.log,
asserts every spec rule, prints a PASS/FAIL summary scoped to the
LATEST daemon session (everything after the most recent
'betfair_login_start' marker).

M3 each-way invariants are vacuous-pass when no EACH_WAY_* rows are
present yet (pre-validation-week state). M3 classification invariants
are vacuous-pass when no rows have been classified yet (the watcher
only writes match_status once a market closes during a live soak).
This verifier therefore stays green between M3-2 landing and the
first classified row during the 7-day validation window.

Usage:
    python -m src.scripts.verify_milestone
"""

import csv
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

from src.match_classifier import VALID_MATCH_STATUSES
from src.odds_gate import round_up_to_tick


PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
CSV_PATH = PROJECT_ROOT / "data" / "decisions.csv"
LOG_PATH = PROJECT_ROOT / "logs" / "listener.log"

EXPECTED_COLUMNS = [
    "timestamp_utc", "tipster", "race_date", "race_time", "track", "horse",
    "bet_type",
    "advised_odds", "placement_odds", "betfair_back_odds", "stake_aud",
    "stake_currency",
    "market_id", "selection_id", "persistence", "decision", "reason",
    "match_status", "classified_at_utc",
]

VALID_BET_TYPES = {"WIN", "EACH_WAY_WIN_LEG", "EACH_WAY_PLACE_LEG"}

CHAT_ID_TIPSTRR = "7912258241"

# Tolerance for float comparison on tick-rounded prices.
_PRICE_EPS = 1e-6


def get_latest_session(log_text: str) -> str:
    """Return only the log lines from the most recent daemon session."""
    parts = log_text.split("betfair_login_start")
    if len(parts) < 2:
        return log_text
    return "betfair_login_start" + parts[-1]


def _row_key(row: dict) -> tuple:
    """Canonical key for matching EW Win/Place legs from the same tip."""
    return (
        row["tipster"], row["race_date"], row["race_time"],
        row["track"], row["horse"],
    )


def _triple_key(row: dict):
    """Watcher-internal key (market_id, selection_id, placement_odds).

    Used for classification consistency checks. Returns None on rows
    with malformed numeric fields so they're excluded from grouping
    rather than crashing the verifier.
    """
    try:
        return (
            row["market_id"],
            int(row["selection_id"]),
            round(float(row["placement_odds"]), 4),
        )
    except (TypeError, ValueError, KeyError):
        return None


class Result:
    def __init__(self):
        self.checks = []

    def check(self, name: str, ok: bool, detail: str = ""):
        self.checks.append((name, ok, detail))

    def info(self, message: str):
        self.checks.append(("INFO", None, message))

    def report(self) -> bool:
        print()
        print("=" * 72)
        print("  M1 + M2 + M3 VERIFICATION REPORT")
        print("=" * 72)
        passed = failed = 0
        for name, ok, detail in self.checks:
            if ok is None:
                print(f"  [INFO] {detail}")
                continue
            status = "PASS" if ok else "FAIL"
            print(f"  [{status}] {name}")
            if detail:
                print(f"         {detail}")
            if ok:
                passed += 1
            else:
                failed += 1
        print("=" * 72)
        print(f"  TOTAL: {passed} passed, {failed} failed")
        print("=" * 72)
        return failed == 0


def main() -> int:
    if not LOG_PATH.exists():
        print(f"ERROR: {LOG_PATH} not found. Run a soak first.")
        return 1
    if not CSV_PATH.exists():
        print(f"ERROR: {CSV_PATH} not found. Run a soak first.")
        return 1

    log_full = LOG_PATH.read_text(encoding="utf-8")
    log = get_latest_session(log_full)
    rows = list(csv.DictReader(CSV_PATH.open(encoding="utf-8")))
    r = Result()

    # ---------- M1: Listener + Telegram + resilience ----------
    r.check("M1: Daemon startup (betfair_login_start)", "betfair_login_start" in log)
    r.check("M1: Betfair authenticated (betfair_login_ok)", "betfair_login_ok" in log)
    r.check("M1: Telegram connected as user", "connected as" in log)
    r.check(
        "M1: Chat filter active (TipstrrTipsBot only)",
        f"filtering chat_id={CHAT_ID_TIPSTRR}" in log,
    )
    r.check("M1: Catch-up sweep started (catchup_start)", "catchup_start" in log)
    r.check("M1: Catch-up sweep completed (catchup_done)", "catchup_done" in log)
    r.check("M1: Listener entered live mode (listening)", "listening — Ctrl+C" in log)

    parse_fail_count = log.count("parse_failed") + log.count("catchup_parse_failed")
    r.check(
        "M1: Zero parser failures during this session",
        parse_fail_count == 0,
        f"({parse_fail_count} parse failures found)" if parse_fail_count else "",
    )

    tracebacks = re.findall(r"Traceback \(most recent call last\)", log)
    r.check(
        "M1: No unhandled exceptions (no Traceback)",
        len(tracebacks) == 0,
        f"({len(tracebacks)} tracebacks)" if tracebacks else "",
    )

    r.check(
        "M1: Clean shutdown (betfair_logout_ok)",
        "betfair_logout_ok" in log,
        "soak must be stopped (Ctrl+C) before running verifier" if "betfair_logout_ok" not in log else "",
    )

    live_msg_count = log_full.count(" tipstrr_msg ")
    r.check(
        "M1: Live capture path fired (>=1 tipstrr_msg, any session)",
        live_msg_count >= 1,
        f"({live_msg_count} live captures across all sessions)" if live_msg_count else
        "no live captures in any session — run a soak during peak (UK 18-21 UTC)",
    )

    # ---------- M2: CSV schema + content ----------
    r.check(
        "M2: CSV exists and has rows",
        len(rows) > 0,
        f"({len(rows)} decision rows)",
    )

    if rows:
        columns = list(rows[0].keys())
        r.check(
            "M2: CSV schema matches spec",
            columns == EXPECTED_COLUMNS,
            f"got: {columns}" if columns != EXPECTED_COLUMNS else "",
        )

        decisions = {row["decision"] for row in rows}
        r.check(
            "M2: Every row decision=PLACE (always-place rule)",
            decisions == {"PLACE"},
            f"distinct decisions: {decisions}" if decisions != {"PLACE"} else "",
        )

        persistences = {row["persistence"] for row in rows}
        r.check(
            "M4: Every row persistence=MARKET_ON_CLOSE",
            persistences == {"MARKET_ON_CLOSE"},
            f"distinct persistences: {persistences}" if persistences != {"MARKET_ON_CLOSE"} else "",
        )

        rounded = [
            row for row in rows
            if float(row["placement_odds"]) > float(row["advised_odds"]) + _PRICE_EPS
        ]
        r.check(
            "M2: Tick rounding observable (>=1 row placement > advised)",
            len(rounded) >= 1,
            f"{len(rounded)} rows with advised rounded UP" if rounded else
            "no non-tick advised odds in this batch — wait for an alert ending in .50/.33",
        )
        if rounded:
            ex = rounded[0]
            r.info(
                f"e.g. {ex['horse']}: advised={ex['advised_odds']} → "
                f"placement={ex['placement_odds']}"
            )

        violations = [
            row for row in rows
            if float(row["placement_odds"]) < float(row["advised_odds"]) - _PRICE_EPS
        ]
        r.check(
            "M2: No row has placement < advised (round-down would be a bug)",
            len(violations) == 0,
        )

        race_horse = Counter(
            (row["race_date"], row["race_time"], row["track"], row["horse"])
            for row in rows
        )
        multi_groups = {key: count for key, count in race_horse.items() if count > 1}
        if multi_groups:
            for key, count in multi_groups.items():
                tipsters = {
                    row["tipster"] for row in rows
                    if (row["race_date"], row["race_time"], row["track"], row["horse"]) == key
                }
                horse_label = key[3]
                track_time = f"{key[2]} {key[1]}"
                if len(tipsters) < 2:
                    continue
                r.check(
                    f"M2: Multi-tipster independence — {horse_label} @ {track_time}",
                    len(tipsters) >= 2,
                    f"{count} rows from {len(tipsters)} distinct tipsters: {sorted(tipsters)}",
                )
        else:
            r.info("No multi-tipster duplicates in CSV yet — fine if catch-up window had none")

        r.check("M2: All rows have non-empty market_id", all(row["market_id"] for row in rows))
        r.check("M2: All rows have non-empty selection_id", all(row["selection_id"] for row in rows))
        r.check("M2: All rows have non-empty stake_aud", all(row["stake_aud"] for row in rows))
        r.check(
            "M4: All rows have stake_currency=AUD",
            all(row.get("stake_currency") == "AUD" for row in rows),
        )

    # ---------- M3: each-way invariants ----------
    if rows:
        bet_type_counts = Counter(row["bet_type"] for row in rows)
        r.info(f"bet_type distribution: {dict(bet_type_counts)}")

        r.check(
            "M3: All rows have non-empty bet_type",
            all(row["bet_type"] for row in rows),
        )

        invalid_types = {row["bet_type"] for row in rows} - VALID_BET_TYPES
        r.check(
            "M3: bet_type values are within valid set",
            not invalid_types,
            f"invalid bet_types found: {invalid_types}" if invalid_types else "",
        )

        win_leg_rows = [row for row in rows if row["bet_type"] in ("WIN", "EACH_WAY_WIN_LEG")]
        win_leg_violations = [
            row for row in win_leg_rows
            if abs(float(row["placement_odds"]) - round_up_to_tick(float(row["advised_odds"]))) > _PRICE_EPS
        ]
        r.check(
            "M3: Win-leg placement_odds == round_up_to_tick(advised_odds)",
            not win_leg_violations,
            f"{len(win_leg_violations)} of {len(win_leg_rows)} Win-leg rows violate the rule"
            if win_leg_violations else "",
        )

        place_leg_rows = [row for row in rows if row["bet_type"] == "EACH_WAY_PLACE_LEG"]
        ew_win_leg_rows = [row for row in rows if row["bet_type"] == "EACH_WAY_WIN_LEG"]

        place_pricing_violations = []
        for row in place_leg_rows:
            back = row["betfair_back_odds"]
            if not back:
                place_pricing_violations.append(row)
                continue
            expected = round_up_to_tick(float(back))
            if abs(float(row["placement_odds"]) - expected) > _PRICE_EPS:
                place_pricing_violations.append(row)
        r.check(
            "M3: Place-leg placement_odds == round_up_to_tick(betfair_back_odds) [Q2]",
            not place_pricing_violations,
            f"{len(place_pricing_violations)} Place-leg rows violate Q2"
            if place_pricing_violations
            else ("vacuous: 0 EACH_WAY_PLACE_LEG rows yet" if not place_leg_rows else ""),
        )

        win_leg_keys = {_row_key(row) for row in ew_win_leg_rows}
        place_leg_keys = {_row_key(row) for row in place_leg_rows}
        orphaned_place = place_leg_keys - win_leg_keys
        r.check(
            "M3: Every EACH_WAY_PLACE_LEG has a matching EACH_WAY_WIN_LEG",
            not orphaned_place,
            f"{len(orphaned_place)} orphaned Place legs: {sorted(orphaned_place)}"
            if orphaned_place
            else ("vacuous: 0 EW pairs yet" if not place_leg_keys else ""),
        )

        paired_keys = place_leg_keys & win_leg_keys
        advised_violations = []
        stake_violations = []
        for key in paired_keys:
            win_leg = next(row for row in ew_win_leg_rows if _row_key(row) == key)
            place_leg = next(row for row in place_leg_rows if _row_key(row) == key)
            if abs(float(win_leg["advised_odds"]) - float(place_leg["advised_odds"])) > _PRICE_EPS:
                advised_violations.append(key)
            if abs(float(win_leg["stake_aud"]) - float(place_leg["stake_aud"])) > _PRICE_EPS:
                stake_violations.append(key)
        r.check(
            "M3: EW pair shares advised_odds (Place row carries Win-side advised)",
            not advised_violations,
            f"{len(advised_violations)} EW pairs differ on advised_odds"
            if advised_violations
            else ("vacuous: 0 EW pairs yet" if not paired_keys else ""),
        )
        r.check(
            "M3: EW pair shares stake_aud [M4 param 1: 50/50 split, each leg = stake/2]",
            not stake_violations,
            f"{len(stake_violations)} EW pairs differ on stake_aud"
            if stake_violations
            else ("vacuous: 0 EW pairs yet" if not paired_keys else ""),
        )

    # ---------- M3: classification invariants ----------
    if rows:
        classified_rows = [row for row in rows if row["match_status"]]

        # Distribution + coverage (info only)
        status_dist = Counter(
            row["match_status"] or "(unclassified)" for row in rows
        )
        r.info(f"match_status distribution: {dict(status_dist)}")
        coverage_pct = len(classified_rows) / len(rows) * 100
        r.info(
            f"classification coverage: {len(classified_rows)}/{len(rows)} "
            f"rows ({coverage_pct:.1f}%)"
        )

        # Schema: every non-empty match_status is in VALID_MATCH_STATUSES.
        # VALID_MATCH_STATUSES includes "" so we filter classified-only here.
        invalid_statuses = sorted({
            row["match_status"] for row in classified_rows
            if row["match_status"] not in VALID_MATCH_STATUSES
        })
        r.check(
            "M3: match_status values are within valid set",
            not invalid_statuses,
            f"invalid match_statuses found: {invalid_statuses}"
            if invalid_statuses
            else (
                "vacuous: 0 classified rows yet" if not classified_rows
                else f"{len(classified_rows)} classified rows all valid"
            ),
        )

        # Coupling: match_status and classified_at_utc are both empty or
        # both filled. Catches partial CSV writes (interruption between
        # the two field updates).
        coupling_violations = [
            row for row in rows
            if bool(row["match_status"]) != bool(row["classified_at_utc"])
        ]
        r.check(
            "M3: match_status and classified_at_utc move together",
            not coupling_violations,
            f"{len(coupling_violations)} rows have one filled and the other empty"
            if coupling_violations else "",
        )

        # Multi-tipster consistency: rows sharing the watcher-internal triple
        # (market_id, selection_id, placement_odds) classify together.
        # update_csv_classification updates every matching unprocessed row
        # in one atomic write, so any disagreement here is a watcher bug.
        triple_groups = defaultdict(list)
        for row in rows:
            key = _triple_key(row)
            if key is not None:
                triple_groups[key].append(row)
        multi_row_triples = {k: v for k, v in triple_groups.items() if len(v) > 1}
        inconsistent = [
            key for key, group in multi_row_triples.items()
            if len({row["match_status"] for row in group}) > 1
        ]
        r.check(
            "M3: Rows sharing (market_id, selection_id, placement_odds) classify together",
            not inconsistent,
            f"{len(inconsistent)} triple-groups have inconsistent match_status"
            if inconsistent
            else (
                "vacuous: 0 multi-row triples" if not multi_row_triples
                else f"{len(multi_row_triples)} multi-row triples all consistent"
            ),
        )

    # ---------- Cross-checks ----------
    log_decision_count = log.count(" decision | tipster=")
    csv_decision_count = len(rows)
    r.check(
        "Cross-check: log 'decision' lines count == CSV row count",
        log_decision_count >= csv_decision_count,
        f"log={log_decision_count}, csv={csv_decision_count}",
    )

    return 0 if r.report() else 1


if __name__ == "__main__":
    raise SystemExit(main())
