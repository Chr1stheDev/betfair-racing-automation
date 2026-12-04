"""Smoke test: full pipeline parse -> market -> runner -> odds -> placement record."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from src.betfair_auth import get_client
from src.betfair_markets import (
    find_market,
    find_runner,
    MarketLookupError,
)
from src.odds_gate import evaluate, fetch_back_odds, get_stake, log_decision
from src.parser import parse_tip


def main() -> int:
    fixture = Path(__file__).resolve().parent.parent.parent / "tests" / "fixtures" / "alert_smoke.txt"
    raw = fixture.read_text(encoding="utf-8")
    tip = parse_tip(raw)
    print(f"Tip: {tip.horse} at {tip.track}, {tip.race_date} {tip.race_time}")
    print(f"Advised: {tip.advised_odds} with {tip.bookmaker}")

    stake = get_stake()
    print(f"Stake: GBP {stake:.2f}")

    client = get_client()
    try:
        market = find_market(client, tip)
        print(f"Market: {market.market_id} '{market.market_name}' @ {market.venue}")

        runner = find_runner(market, tip.horse)
        print(f"Runner: {runner.selection_id} '{runner.runner_name}' (score={runner.match_score})")

        betfair_odds = fetch_back_odds(client, market.market_id, runner.selection_id)
        print(f"Betfair best back: {betfair_odds}")

        record = evaluate(tip, market, runner, betfair_odds, stake)
        print(f"Decision:        {record.decision}")
        print(f"Placement odds:  {record.placement_odds:.2f}  (advised {record.advised_odds:.2f})")
        print(f"Betfair back:    {record.betfair_back_odds}")
        print(f"Persistence:     {record.persistence}")
        print(f"Stake:           AUD {record.stake_aud:.2f}")
        print(f"Reason:          {record.reason}")

        log_decision(record)
        print(f"Logged to data/decisions.csv")
        return 0
    except MarketLookupError as e:
        print(f"LOOKUP FAILED: {e}")
        return 1
    finally:
        client.logout()


if __name__ == "__main__":
    raise SystemExit(main())
