#!/usr/bin/env python3
"""
Daily operational report for the live win-only system, delivered via Telegram.

Settled results + P&L from Betfair cleared orders; open positions from current
orders (both filtered to our strategy ref). Horse/tipster/advised context joined
from data/decisions.csv by (market_id, selection_id). Sent via the admin bot
because the host blocks outbound SMTP.

Usage:
    python scripts/daily_report.py             # print only
    python scripts/daily_report.py --hours 48  # widen settled window
    python scripts/daily_report.py --send       # also send via Telegram

Recipients: REPORT_TELEGRAM_IDS in .env (comma-separated) required when --send is used.
Token: ADMIN_BOT_TOKEN in .env.
"""
from __future__ import annotations

import argparse
import csv
import html
import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from src.betfair_auth import get_client

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CSV_PATH = PROJECT_ROOT / "data" / "decisions.csv"
STRATEGY_REF = "tipstrr-m4"
load_dotenv(PROJECT_ROOT / "config" / ".env")


def _g(obj, name, default=None):
    return getattr(obj, name, default)


def load_csv_context():
    ctx = {}
    if CSV_PATH.exists():
        with CSV_PATH.open(newline="") as f:
            for row in csv.DictReader(f):
                key = (str(row.get("market_id", "")).strip(),
                       str(row.get("selection_id", "")).strip())
                ctx[key] = row
    return ctx


def _ours(o):
    return _g(o, "customer_strategy_ref") == STRATEGY_REF


def fetch_settled(client, since):
    rep = client.betting.list_cleared_orders(
        bet_status="SETTLED", customer_strategy_refs=[STRATEGY_REF]
    )
    out = []
    for o in list(_g(rep, "orders", []) or []):
        if not _ours(o):
            continue
        sd = _g(o, "settled_date")
        if sd is not None and sd.tzinfo is None:
            sd = sd.replace(tzinfo=timezone.utc)
        if sd is None or sd >= since:
            out.append(o)
    return out


def fetch_open(client):
    rep = client.betting.list_current_orders(customer_strategy_refs=[STRATEGY_REF])
    return [o for o in list(_g(rep, "orders", []) or []) if _ours(o)]


def _ctx(ctx, o):
    return ctx.get((str(_g(o, "market_id")), str(_g(o, "selection_id")))) or {}


def build_report(settled, open_orders, ctx, since):
    L = []
    now = datetime.now(timezone.utc)
    L += ["=" * 64, "  TIPSTRR -> BETFAIR DAILY REPORT",
          f"  Generated {now:%Y-%m-%d %H:%M} UTC", "=" * 64, ""]

    L.append(f"SETTLED (since {since:%Y-%m-%d %H:%M} UTC)")
    if not settled:
        L.append("  (none)")
    else:
        won = lost = 0
        net = staked = 0.0
        for o in settled:
            r = _ctx(ctx, o)
            horse = r.get("horse", f"sel {_g(o, 'selection_id')}")
            outcome = str(_g(o, "bet_outcome", "?"))
            profit = float(_g(o, "profit", 0.0) or 0.0)
            size = float(_g(o, "size_settled", 0.0) or 0.0)
            net += profit
            staked += size
            if outcome.upper() == "WON":
                won += 1
            elif outcome.upper() == "LOST":
                lost += 1
            L.append(
                f"  {horse} @ {r.get('track','?')} {r.get('race_time','?')} | "
                f"{outcome} | advised {r.get('advised_odds','?')} "
                f"matched {_g(o, 'price_matched','?')} | stake {size:.2f} | "
                f"P&L {profit:+.2f}"
            )
        L += ["", f"  Totals: {len(settled)} settled | {won} won / {lost} lost | "
                  f"staked {staked:.2f} | net P&L {net:+.2f}"]
    L.append("")

    L.append("OPEN POSITIONS")
    if not open_orders:
        L.append("  (none)")
    else:
        for o in open_orders:
            r = _ctx(ctx, o)
            ps = _g(o, "price_size")
            price = _g(ps, "price", "?") if ps else "?"
            size = _g(ps, "size", "?") if ps else "?"
            matched = float(_g(o, "size_matched", 0.0) or 0.0)
            L.append(
                f"  {r.get('horse', 'sel ' + str(_g(o,'selection_id')))} @ "
                f"{r.get('track','?')} {r.get('race_time','?')} | req {price} | "
                f"stake {size} | {_g(o,'status','?')} | matched {matched:.2f}"
            )
    L += ["", "=" * 64]
    return "\n".join(L)


def send_telegram(body):
    token = os.environ["ADMIN_BOT_TOKEN"]
    recipients = os.environ.get("REPORT_TELEGRAM_IDS", "")
    if not recipients.strip():
        print("REPORT_TELEGRAM_IDS is not set in config/.env: nobody to send to.", file=sys.stderr)
        return False
    text = "<pre>" + html.escape(body) + "</pre>"
    ok = False
    for chat_id in [c.strip() for c in recipients.split(",") if c.strip()]:
        data = json.dumps({"chat_id": chat_id, "text": text,
                           "parse_mode": "HTML"}).encode()
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=data, headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=20)
            ok = True
        except Exception as e:
            print(f"telegram send failed for {chat_id}: {e}", file=sys.stderr)
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=int, default=24)
    ap.add_argument("--send", action="store_true")
    args = ap.parse_args()
    since = datetime.now(timezone.utc) - timedelta(hours=args.hours)
    ctx = load_csv_context()
    client = get_client()
    try:
        settled = fetch_settled(client, since)
        open_orders = fetch_open(client)
    finally:
        try:
            client.logout()
        except Exception:
            pass
    report = build_report(settled, open_orders, ctx, since)
    print(report)
    if args.send:
        ok = send_telegram(report)
        print("\n[sent to Telegram]" if ok else "\n[Telegram send FAILED]", file=sys.stderr)
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
