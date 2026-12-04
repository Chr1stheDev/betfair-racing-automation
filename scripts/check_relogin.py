#!/usr/bin/env python3
"""Live check of automatic Betfair re-login. Places NO bets.

Opens its own Betfair session (separate from the running daemon, which is
not touched), deliberately kills that session on Betfair's side, then
checks the client heals itself:

  Test 1: a betting call with a dead session  -> re-login + retry succeeds
  Test 2: keep_alive with a dead session      -> re-login succeeds

Usage (on the server):
    cd /root/racing-automation && PYTHONPATH=. .venv/bin/python scripts/check_relogin.py
"""
import logging
import sys

from src.betfair_auth import get_client


def _kill_session(client) -> str:
    """Log the current token out on Betfair's side, then put the now-dead
    token back on the client, exactly like a session that expired."""
    dead = client.session_token
    client.logout()
    client.set_session_token(dead)
    return dead


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, stream=sys.stdout,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    results = []
    client = get_client()
    print("logged in, auto-relogin installed:",
          getattr(client, "_auto_relogin_installed", False))
    try:
        dead = _kill_session(client)
        try:
            client.betting.list_event_types()
            ok = client.session_token != dead and client._relogin.attempts == 1
        except Exception as e:
            print("betting call raised:", repr(e)[:400])
            ok = False
        results.append(("Test 1: betting call heals dead session", ok))

        dead = _kill_session(client)
        try:
            client.keep_alive()
            ok = client.session_token != dead and client._relogin.attempts == 2
        except Exception as e:
            print("keep_alive raised:", repr(e)[:400])
            ok = False
        results.append(("Test 2: keep_alive heals dead session", ok))
    finally:
        try:
            client.logout()
        except Exception:
            pass

    print()
    for name, ok in results:
        print(("PASS  " if ok else "FAIL  ") + name)
    all_ok = len(results) == 2 and all(ok for _, ok in results)
    print("ALL PASS" if all_ok else "SOMETHING FAILED, send this output to the developer")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
