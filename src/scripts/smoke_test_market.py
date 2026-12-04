"""Smoke test: parse a fixture alert, look up its Betfair market and runner."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from src.betfair_auth import get_client
from src.betfair_markets import (
    find_market,
    find_runner,
    MarketNotFoundError,
    RunnerNotFoundError,
    AmbiguousRunnerError,
)
from src.parser import parse_tip


def main() -> int:
    fixture = Path(__file__).resolve().parent.parent.parent / "tests" / "fixtures" / "alert_smoke.txt"
    raw = fixture.read_text(encoding="utf-8")
    tip = parse_tip(raw)
    print(f"Tip: {tip.horse} at {tip.track}, {tip.race_date} {tip.race_time}")

    client = get_client()
    try:
        match = find_market(client, tip)
        print(f"Market: {match.market_id} '{match.market_name}' @ {match.venue}")
        print(f"Start:  {match.start_time}")
        print(f"Runners in market: {len(match.runners)}")

        runner = find_runner(match, tip.horse)
        print(f"Runner match: {runner.selection_id} '{runner.runner_name}' (score={runner.match_score})")
        return 0
    except MarketNotFoundError as e:
        print(f"MARKET MISS: {e}")
        return 1
    except RunnerNotFoundError as e:
        print(f"RUNNER MISS: {e}")
        return 1
    except AmbiguousRunnerError as e:
        print(f"AMBIGUOUS: {e}")
        return 1
    finally:
        client.logout()


if __name__ == "__main__":
    raise SystemExit(main())
