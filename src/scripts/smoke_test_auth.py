"""Smoke test: log in, fetch account funds, log out. Confirms creds + app key."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from src.betfair_auth import get_client


def main() -> int:
    client = get_client()
    try:
        funds = client.account.get_account_funds()
        print(
            f"Logged in. Wallet={funds.wallet} "
            f"available_to_bet={funds.available_to_bet_balance} "
            f"exposure={funds.exposure}"
        )
        return 0
    finally:
        client.logout()


if __name__ == "__main__":
    raise SystemExit(main())
