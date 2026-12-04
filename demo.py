#!/usr/bin/env python3
"""Shows the pipeline working without any account.

Reads the sample alerts in tests/fixtures, parses each one with the real parser, then runs the
real orchestrator against a small fake exchange (the same technique the test suite uses).
Nothing is sent anywhere and no file is written.

    python demo.py
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.betfair_markets import MarketMatch, RunnerMatch
from src.orchestrator import SessionKeeper, handle_tip
from src.parser import TipParseError, parse_tip

FIXTURES = Path(__file__).resolve().parent / "tests" / "fixtures"
STAKE = 10.0


def fake_market(client, tip) -> MarketMatch:
    hour, minute = (int(x) for x in tip.race_time.split(":"))
    start = datetime(tip.race_date.year, tip.race_date.month, tip.race_date.day, hour, minute, tzinfo=timezone.utc)
    return MarketMatch(market_id=f"1.{abs(hash((tip.track, tip.race_time))) % 10**9}", market_name="Win",
                       venue=tip.track, start_time=start, runners=[], event_id="30000000")


def fake_runner(market, horse) -> RunnerMatch:
    return RunnerMatch(selection_id=abs(hash(horse)) % 10**8, runner_name=horse, match_score=100)


def main() -> int:
    logging.disable(logging.CRITICAL)          # keep the demo output to the table below
    decisions = []
    print(f"{'tipster':<16} {'race':<24} {'horse':<20} {'advised':>7}  decision")
    print("-" * 115)
    with patch("src.orchestrator.find_market", side_effect=fake_market), \
         patch("src.orchestrator.find_runner", side_effect=fake_runner), \
         patch("src.orchestrator.fetch_back_odds", side_effect=lambda *a, **k: 5.0), \
         patch("src.orchestrator.log_decision", side_effect=decisions.append):
        for path in sorted(FIXTURES.glob("alert_0*.txt")):
            try:
                tip = parse_tip(path.read_text(encoding="utf-8"), today=date(2026, 5, 1))
            except TipParseError as exc:
                print(f"{path.name}: not a tip ({exc})")
                continue
            before = len(decisions)
            handle_tip(tip, MagicMock(), MagicMock(spec=SessionKeeper), stake=STAKE)
            race = f"{tip.race_date:%d %b} {tip.race_time} {tip.track}"
            outcome = "skipped: each way tip (win only mode)" if tip.is_each_way else "no decision"
            if len(decisions) > before:
                rec = decisions[-1]
                outcome = f"BSP back bet ({rec.persistence}), stake {rec.stake_aud:.2f}"
            print(f"{tip.tipster[:16]:<16} {race[:24]:<24} {tip.horse[:20]:<20} {tip.advised_odds:>7.2f}  {outcome}")
    print("-" * 115)
    print(f"{len(decisions)} bets decided from {len(list(FIXTURES.glob('alert_0*.txt')))} sample alerts. "
          "Simulation only: no bet was sent.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
