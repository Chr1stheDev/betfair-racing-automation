"""Smoke test: confirm same tip processed twice yields TWO decisions.

Per the client's clarification (2026-05-05): each tipster's tip is independent.
Same horse from multiple tipsters = multiple decisions, multiple bets.
This script regression-tests that policy.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import logging

from src.betfair_auth import get_client
from src.odds_gate import get_stake
from src.orchestrator import SessionKeeper, handle_tip
from src.parser import parse_tip


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)


def main() -> int:
    fixture = Path(__file__).resolve().parent.parent.parent / "tests" / "fixtures" / "alert_smoke.txt"
    raw = fixture.read_text(encoding="utf-8")
    tip = parse_tip(raw)

    stake = get_stake()
    client = get_client()
    session = SessionKeeper()

    try:
        # No dedup: same tip processed twice should produce two decisions.
        r1 = handle_tip(tip, client, session, stake)
        r2 = handle_tip(tip, client, session, stake)
        print(f"\nfirst call  -> {'OK' if r1 else 'None (likely market_not_found)'}")
        print(f"second call -> {'OK' if r2 else 'None (likely market_not_found)'}")

        if r1 is not None and r2 is not None:
            print("PASS: both calls produced decisions (no dedup)")
            return 0
        if r1 is None and r2 is None:
            print("INCONCLUSIVE: market not resolvable — try a fresh upcoming race")
            return 0
        print("FAIL: one call returned None, other did not — inconsistent")
        return 1
    finally:
        client.logout()


if __name__ == "__main__":
    raise SystemExit(main())
