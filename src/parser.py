"""Tipstrr alert parser.

Turns raw multi-line alert text into a structured Tip object.

Tipstrr sends alerts as Markdown: bold (`**...**`) on horse name and stake,
links (`[label](url)`) on the View Tip and SPEEDYBET footer. We strip those
in a normalization pass first, then parse the cleaned blocks.

Expected format AFTER normalization (blocks separated by blank lines):

    NEW TIP ALERT

    🏇<tipster name>🏇

    <Weekday> <day> <Month>
    HH:MM <Track>

    <Horse Name>           (optionally with " (Each way)" suffix)
    Stake: <units>/<total>
    <decimal odds> with <bookmaker>

    View Tip

    SPEEDYBET

The "(Each way)" suffix on the horse line is detected, stripped from the
returned horse name, and surfaced as Tip.is_each_way=True. Everything
downstream sees a clean horse name plus a separate boolean flag.

Raises TipParseError on any structural deviation.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date


class TipParseError(ValueError):
    """Raised when alert text doesn't match the expected Tipstrr format."""


@dataclass(frozen=True)
class Tip:
    tipster: str
    race_date: date
    race_time: str       # "14:20" — kept as string, paired with track for Betfair market matching
    track: str
    horse: str           # Clean horse name; "(Each way)" suffix is stripped (see is_each_way below)
    stake_units: int
    stake_total: int
    advised_odds: float
    bookmaker: str       # informational only; ignored by odds gate
    raw_text: str        # full original alert (with markdown), for audit logging
    is_each_way: bool = False  # True when horse line ended with "(Each way)" (case-insensitive).
                               # Defaulted-last so positional Tip(...) calls with the original 10
                               # args remain valid; parser always sets it explicitly.


# --- Markdown stripping -------------------------------------------------------
# **bold** -> bare text. Non-greedy so it doesn't span paragraphs.
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
# [label](url) -> just the label. Both groups non-greedy w/ negated character classes.
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")


def _strip_markdown(text: str) -> str:
    text = _BOLD_RE.sub(r"\1", text)
    text = _LINK_RE.sub(r"\1", text)
    return text


# --- Patterns -----------------------------------------------------------------
_HEADER = "NEW TIP ALERT"

# 🏇<name>🏇 — match either horse-racing emoji (U+1F3C7) or horse (U+1F407).
_TIPSTER_RE = re.compile(r"^[\U0001F3C7\U0001F407]\s*(.+?)\s*[\U0001F3C7\U0001F407]$")

# "Tuesday 28 April" — weekday is informational; we parse day + month only.
_DATE_RE = re.compile(r"^[A-Za-z]+\s+(\d{1,2})\s+([A-Za-z]+)$")

# "14:20 Southwell"
_TIME_TRACK_RE = re.compile(r"^(\d{2}):(\d{2})\s+(.+)$")

# "Stake: 10/10"
_STAKE_RE = re.compile(r"^Stake:\s*(\d+)\s*/\s*(\d+)$")

# "8.50 with Betfair" / "13.00 with Paddy Power" / "7.50 with bet365"
_ODDS_RE = re.compile(r"^(\d+(?:\.\d+)?)\s+with\s+(.+)$")

# Trailing "(Each way)" marker on the horse line. End-anchored, case-insensitive,
# whitespace-tolerant. Anchoring on $ means a horse legitimately named e.g.
# "Highway Star" cannot be false-stripped.
_EACH_WAY_SUFFIX_RE = re.compile(r"\s*\(\s*Each\s+way\s*\)\s*$", re.IGNORECASE)

_MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4,
    "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
}


def _infer_year(day: int, month: int, today: date | None = None) -> int:
    """Pick the most plausible year for a (day, month) without a year.

    If the resulting date would be more than 7 days in the past, assume next year.
    Handles end-of-year rollover (alert on Dec 30 talking about Jan 2).
    """
    today = today or date.today()
    candidate = date(today.year, month, day)
    if (today - candidate).days > 7:
        return today.year + 1
    return today.year


def parse_tip(text: str, *, today: date | None = None) -> Tip:
    """Parse a Tipstrr alert. Raises TipParseError on any deviation."""
    raw = text

    # 1. Strip markdown.
    cleaned = _strip_markdown(text)

    # 2. Normalise: strip outer whitespace, strip per-line trailing whitespace,
    #    collapse runs of blank lines to exactly one.
    cleaned = "\n".join(line.rstrip() for line in cleaned.strip().splitlines())
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)

    # 3. Split into blocks separated by blank lines.
    blocks = [b.strip() for b in cleaned.split("\n\n") if b.strip()]

    # Expected blocks (in order):
    #   0: header              "NEW TIP ALERT"
    #   1: tipster             "🏇Northern Form🏇"
    #   2: date + time/track   "Tuesday 28 April\n14:20 Southwell"
    #   3: horse + stake + odds (3 lines)
    #   4: "View Tip"          (after markdown stripping)
    #   5: "SPEEDYBET"         (after markdown stripping)
    if len(blocks) < 4:
        raise TipParseError(
            f"expected at least 4 blocks, got {len(blocks)}: {blocks!r}"
        )

    # Block 0 — header
    if blocks[0] != _HEADER:
        raise TipParseError(f"missing/invalid header: {blocks[0]!r}")

    # Block 1 — tipster
    m = _TIPSTER_RE.match(blocks[1])
    if not m:
        raise TipParseError(f"tipster block doesn't match 🏇<name>🏇: {blocks[1]!r}")
    tipster = m.group(1).strip()

    # Block 2 — date + time/track (2 lines)
    date_block_lines = blocks[2].splitlines()
    if len(date_block_lines) != 2:
        raise TipParseError(
            f"date block expected 2 lines, got {len(date_block_lines)}: {blocks[2]!r}"
        )
    date_line, time_track_line = date_block_lines

    m = _DATE_RE.match(date_line)
    if not m:
        raise TipParseError(f"date line doesn't match '<Weekday> <DD> <Month>': {date_line!r}")
    day = int(m.group(1))
    month_name = m.group(2).lower()
    if month_name not in _MONTHS:
        raise TipParseError(f"unknown month: {month_name!r}")
    month = _MONTHS[month_name]
    year = _infer_year(day, month, today=today)
    try:
        race_date = date(year, month, day)
    except ValueError as e:
        raise TipParseError(f"invalid date {year}-{month}-{day}: {e}") from e

    m = _TIME_TRACK_RE.match(time_track_line)
    if not m:
        raise TipParseError(f"time/track line doesn't match 'HH:MM <Track>': {time_track_line!r}")
    hh, mm, track = m.group(1), m.group(2), m.group(3).strip()
    if not (0 <= int(hh) < 24 and 0 <= int(mm) < 60):
        raise TipParseError(f"invalid time: {hh}:{mm}")
    race_time = f"{hh}:{mm}"

    # Block 3 — horse + stake + odds (3 lines)
    horse_block_lines = blocks[3].splitlines()
    if len(horse_block_lines) != 3:
        raise TipParseError(
            f"horse block expected 3 lines, got {len(horse_block_lines)}: {blocks[3]!r}"
        )
    horse_line, stake_line, odds_line = horse_block_lines
    horse = horse_line.strip()
    if not horse:
        raise TipParseError("empty horse name")

    # Detect and strip the "(Each way)" suffix.
    is_each_way = bool(_EACH_WAY_SUFFIX_RE.search(horse))
    if is_each_way:
        horse = _EACH_WAY_SUFFIX_RE.sub("", horse).strip()
        if not horse:
            raise TipParseError("each-way suffix found but no horse name remaining")

    m = _STAKE_RE.match(stake_line)
    if not m:
        raise TipParseError(f"stake line doesn't match 'Stake: N/N': {stake_line!r}")
    stake_units, stake_total = int(m.group(1)), int(m.group(2))

    m = _ODDS_RE.match(odds_line)
    if not m:
        raise TipParseError(f"odds line doesn't match '<odds> with <bookmaker>': {odds_line!r}")
    advised_odds = float(m.group(1))
    bookmaker = m.group(2).strip()
    if advised_odds <= 1.0:
        raise TipParseError(f"odds must be > 1.0, got {advised_odds}")

    return Tip(
        tipster=tipster,
        race_date=race_date,
        race_time=race_time,
        track=track,
        horse=horse,
        stake_units=stake_units,
        stake_total=stake_total,
        advised_odds=advised_odds,
        bookmaker=bookmaker,
        raw_text=raw,
        is_each_way=is_each_way,
    )
