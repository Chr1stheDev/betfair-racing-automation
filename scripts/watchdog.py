#!/usr/bin/env python3
"""Watchdog for the racing daemon: alert via Telegram if it is down.

Run periodically by a systemd timer. active/activating/reloading are treated
as healthy. A short re-check after the first bad reading rides out transient
restart blips (the planned daily restart, unattended-upgrades restarts).
Alerts only on a genuine down state confirmed twice, throttled while down.

Usage:
    python scripts/watchdog.py          # normal check (for the timer)
    python scripts/watchdog.py --test   # send a test alert and exit
"""
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

from dotenv import load_dotenv

CONFIG_ENV = Path(__file__).resolve().parent.parent / "config" / ".env"
load_dotenv(CONFIG_ENV)

SERVICE = "racing.service"
HEALTHY_STATES = {"active", "activating", "reloading"}
THROTTLE_FILE = Path("/tmp/racing_watchdog_last_alert")
THROTTLE_SECONDS = 1800
RECHECK_SECONDS = 5


def service_state() -> str:
    r = subprocess.run(
        ["systemctl", "is-active", SERVICE], capture_output=True, text=True
    )
    return r.stdout.strip() or r.stderr.strip()


def send_telegram(text: str) -> bool:
    token = os.environ["ADMIN_BOT_TOKEN"]
    recipients = os.environ.get("WATCHDOG_ALERT_IDS", "")
    if not recipients.strip():
        print("WATCHDOG_ALERT_IDS is not set in config/.env: nobody to alert.", file=sys.stderr)
        return False
    ok = False
    for chat_id in [c.strip() for c in recipients.split(",") if c.strip()]:
        data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode()
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage", data=data
        )
        try:
            urllib.request.urlopen(req, timeout=15)
            ok = True
        except Exception as e:
            print(f"send failed for {chat_id}: {e}", file=sys.stderr)
    return ok


def _recently_alerted() -> bool:
    try:
        return (time.time() - float(THROTTLE_FILE.read_text().strip())) < THROTTLE_SECONDS
    except Exception:
        return False


def main() -> int:
    if "--test" in sys.argv:
        host = os.uname().nodename
        ok = send_telegram(f"Watchdog test from {host}. If you see this, the watchdog can reach you.")
        print("test alert sent" if ok else "test alert FAILED")
        return 0 if ok else 1

    state = service_state()
    if state in HEALTHY_STATES:
        THROTTLE_FILE.unlink(missing_ok=True)
        return 0

    # First read was bad. Re-check after a short pause to ride out transient
    # restart blips: the planned daily restart and unattended-upgrades restarts
    # both complete in 1-4 seconds and would otherwise false-alarm here.
    time.sleep(RECHECK_SECONDS)
    state = service_state()
    if state in HEALTHY_STATES:
        THROTTLE_FILE.unlink(missing_ok=True)
        return 0

    if _recently_alerted():
        return 0
    host = os.uname().nodename
    send_telegram(
        f"ALERT: racing daemon DOWN\n"
        f"host: {host}\n"
        f"service: {SERVICE} = {state}\n"
        f"systemd did not auto-recover. Check: systemctl status racing"
    )
    try:
        THROTTLE_FILE.write_text(str(time.time()))
    except Exception:
        pass
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
