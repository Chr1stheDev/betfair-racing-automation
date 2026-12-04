#!/usr/bin/env python3
"""Verify a placed Betfair bet by bet_id (current orders first, then cleared)."""
import sys
from src.betfair_auth import get_client


def _g(obj, name, default="?"):
    return getattr(obj, name, default)


def _print_current(o):
    ps = _g(o, "price_size", None)
    price = getattr(ps, "price", None) if ps is not None else None
    size = getattr(ps, "size", None) if ps is not None else None
    print(
        f"  bet_id                = {_g(o, 'bet_id')}\n"
        f"  market_id             = {_g(o, 'market_id')}\n"
        f"  selection_id          = {_g(o, 'selection_id')}\n"
        f"  side                  = {_g(o, 'side')}\n"
        f"  order_type            = {_g(o, 'order_type')}\n"
        f"  persistence_type      = {_g(o, 'persistence_type')}\n"
        f"  requested_price       = {price}\n"
        f"  requested_size        = {size}\n"
        f"  status                = {_g(o, 'status')}\n"
        f"  size_matched          = {_g(o, 'size_matched')}\n"
        f"  size_remaining        = {_g(o, 'size_remaining')}\n"
        f"  average_price_matched = {_g(o, 'average_price_matched')}\n"
        f"  placed_date           = {_g(o, 'placed_date')}\n"
        f"  customer_order_ref    = {_g(o, 'customer_order_ref')}"
    )


def _print_cleared(o):
    print(
        f"  bet_id                = {_g(o, 'bet_id')}\n"
        f"  market_id             = {_g(o, 'market_id')}\n"
        f"  selection_id          = {_g(o, 'selection_id')}\n"
        f"  side                  = {_g(o, 'side')}\n"
        f"  order_type            = {_g(o, 'order_type')}\n"
        f"  persistence_type      = {_g(o, 'persistence_type')}\n"
        f"  price_requested       = {_g(o, 'price_requested')}\n"
        f"  price_matched         = {_g(o, 'price_matched')}\n"
        f"  size_settled          = {_g(o, 'size_settled')}\n"
        f"  bet_outcome           = {_g(o, 'bet_outcome')}\n"
        f"  profit                = {_g(o, 'profit')}\n"
        f"  settled_date          = {_g(o, 'settled_date')}\n"
        f"  customer_order_ref    = {_g(o, 'customer_order_ref')}"
    )


def main():
    if len(sys.argv) != 2:
        print("usage: PYTHONPATH=. python scripts/verify_bet.py <bet_id>")
        return 2
    bet_id = sys.argv[1].strip()
    client = get_client()
    try:
        current = client.betting.list_current_orders(bet_ids=[bet_id])
        orders = list(getattr(current, "orders", []) or [])
        if orders:
            print(f"=== CURRENT order(s) for bet_id={bet_id} ===")
            for o in orders:
                _print_current(o)
            return 0
        cleared = client.betting.list_cleared_orders(bet_status="SETTLED", bet_ids=[bet_id])
        cleared_orders = list(getattr(cleared, "orders", []) or [])
        if cleared_orders:
            print(f"=== CLEARED (settled) order(s) for bet_id={bet_id} ===")
            for o in cleared_orders:
                _print_cleared(o)
            return 0
        print(f"No order found for bet_id={bet_id} (neither current nor cleared).")
        return 1
    finally:
        try:
            client.logout()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
