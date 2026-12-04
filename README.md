# Betfair Racing Automation

A production daemon that turns horse racing tip alerts into Betfair Exchange bets, hands free.

It listens to a tipping service's alert bot on Telegram, parses every alert, finds the same race and runner on Betfair Exchange, and places a Betfair Starting Price (BSP) bet. Everything is logged, deduplicated and monitored, so it can run for months on a small Linux server without anyone watching it.

![Demo: the pipeline on the sample alerts, then the test suite](docs/demo.gif)

*Real output of `python demo.py` and the test suite. No account needed.*

This is a portfolio mirror of a real client project that has been running in production since 2026. All credentials, account IDs, server details and client data are removed. Tipster names in the test fixtures are fictional.

## What it does

1. **Listens** to the alert bot's Telegram messages in real time (Telethon, user account session).
2. **Parses** each alert into a structured tip: tipster, date, time, track, horse, advised odds, each way flag.
3. **Finds the market** on Betfair Exchange by date, time and track, then the runner by fuzzy name match (RapidFuzz).
4. **Decides and places**: one BSP back bet per tip (`MARKET_ON_CLOSE`), with a deterministic order reference so Betfair itself rejects duplicates.
5. **Retries** tips whose market is not ready yet (not BSP eligible, not open) every 5 minutes until the race goes off.
6. **Classifies** each bet after the race (matched before the off or in play) and writes the result back to the audit CSV.
7. **Reports** a daily profit and loss summary by Telegram and **alerts** on critical failures.

## Architecture

```
Tip alert bot (Telegram)
        |
        v
src/listener.py          live handler + 24 h catch-up sweep + 30 min reconcile sweep
        |
        v
src/dedup.py             persistent message-id store (no tip is ever processed twice)
        |
        v
src/parser.py            raw alert text -> Tip
        |
        v
src/orchestrator.py      Tip -> market -> runner -> decision -> placement
   |        |        |
   |        |        +--> src/betfair_placement.py   BSP order, idempotent customerOrderRef
   |        +-----------> src/odds_gate.py           tick rounding, decision record
   +--------------------> src/betfair_markets.py     market and runner lookup
        |
        +--> src/pending_placements.py   retry queue until race off
        +--> src/match_watcher.py        post-race classification
        +--> data/decisions.csv          append-only audit trail

Side services
  src/betfair_session.py   automatic re-login when the Betfair session dies
  src/stake_config.py      stake and pause state, changed live from Telegram
  src/admin_bot.py         /setstake /pause /resume /status /report
  src/alerter.py           throttled critical alerts
  scripts/daily_report.py  settled results and open positions
  scripts/watchdog.py      "daemon is down" alert, run by a systemd timer
  deploy/systemd/          service, watchdog, report and daily restart units
```

## Reliability features

- **No double bets.** Three layers: persistent message-id dedup, a deterministic `customerOrderRef` (SHA-256 of the tip's natural key) that Betfair dedupes server side, and a retry queue that records state before every attempt.
- **Self-healing session.** Betfair calls rejected for an invalid session trigger one re-login and one retry. Failed logins are throttled so an outage cannot become a login storm.
- **Missed-message recovery.** A catch-up sweep on startup and a periodic reconcile sweep cover Telegram disconnects.
- **Simulation by default.** Real bets are sent only when `MANUAL_PLACEMENT_ENABLED=true`. Otherwise every decision is logged and nothing is placed.
- **Live control.** Stake and pause are changed from a private Telegram admin bot and take effect within seconds, with no restart.
- **Operations.** systemd units for the daemon, a watchdog timer, the daily report and a safety restart.

## Run it

Requirements: Python 3.11 or newer.

```bash
git clone https://github.com/Chr1stheDev/betfair-racing-automation.git
cd betfair-racing-automation
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### See it work (no accounts needed)

```bash
python demo.py
```

`demo.py` parses the sample alerts with the real parser and runs the real orchestrator against a small fake exchange. It shows the decision for each alert. Nothing is sent anywhere.

### Run the tests (no accounts needed)

```bash
python -m pytest tests -q
```

284 tests pass offline (6 dormant each-way tests are skipped). They cover the parser, market and runner lookup, tick rounding, the orchestrator, placement, the retry queue, the match watcher, session re-login, the admin bot and the daily report.

### Run the daemon (needs your own accounts)

```bash
cp config/.env.example config/.env     # then fill in your own keys
python -m src.listener
```

You need a Telegram API ID and hash, a Betfair account with an application key, and optionally a bot token from @BotFather for the admin bot. The first start asks for the Telegram login code once and stores the session under `data/`.

Leave `MANUAL_PLACEMENT_ENABLED=false` to run in simulation: decisions go to `data/decisions.csv` and no bet is sent.

### Deploy on a server

Copy the units from `deploy/systemd/` to `/etc/systemd/system/`, adjust the paths, then:

```bash
systemctl daemon-reload
systemctl enable --now racing.service racing-watchdog.timer racing-report.timer racing-restart.timer
```

## Project layout

```
demo.py              the pipeline on the sample alerts, against a fake exchange
src/                 the daemon
src/scripts/         smoke tests, history replay, CSV migrations, milestone verification
scripts/             daily report, watchdog, bet verification, re-login check
tests/               offline test suite and alert fixtures
deploy/systemd/      service and timer units
config/.env.example  every setting the project reads
```

## Stack

Python, Telethon, betfairlightweight, RapidFuzz, pytest, systemd.

## Note

Shared for code review as part of my portfolio. Betting involves financial risk and is restricted in some countries. Use your own accounts and follow the rules of the services you connect to.
