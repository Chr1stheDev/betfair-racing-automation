"""
Betfair Australia authentication.

Interactive (username/password) login — correct for the delayed app key,
which has no certificate requirement. Returns an authenticated APIClient.
Caller owns the session and must call client.logout().
"""

import os
from pathlib import Path

import betfairlightweight
from dotenv import load_dotenv

from src.betfair_session import install_auto_relogin


CONFIG_ENV = Path(__file__).resolve().parent.parent / "config" / ".env"
load_dotenv(CONFIG_ENV)


def get_client() -> betfairlightweight.APIClient:
    """Return a logged-in Betfair AU API client.

    The client re-logs in automatically if its session expires
    (see src/betfair_session.py).
    """
    client = betfairlightweight.APIClient(
        username=os.environ["BETFAIR_USERNAME"],
        password=os.environ["BETFAIR_PASSWORD"],
        app_key=os.environ["BETFAIR_APP_KEY"],
        locale="new_zealand",  # Routes to identitysso.betfair.au + AU API
    )
    client.login_interactive()
    install_auto_relogin(client)
    return client
