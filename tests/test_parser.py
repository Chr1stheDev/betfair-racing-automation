"""Tests for src/parser.py against the known fixtures + failure modes.

Fixtures contain real bytes captured from the Tipstrr bot via Telethon,
including Markdown formatting (`**bold**`, `[label](url)`). The parser
strips markdown internally; tests verify the structured output is correct.
"""
from __future__ import annotations

import unittest
from datetime import date
from pathlib import Path

from src.parser import Tip, TipParseError, parse_tip

FIXTURES_DIR = Path(__file__).parent / "fixtures"
# Fixed reference date so year inference is deterministic regardless of when tests run.
TODAY = date(2026, 4, 29)


def load_fixture(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


class ParseFixtureTests(unittest.TestCase):
    """Each known sample alert must parse into the expected Tip."""

    def test_alert_001_english_lady(self):
        tip = parse_tip(load_fixture("alert_001.txt"), today=TODAY)
        self.assertEqual(tip.tipster, "Northern Form")
        self.assertEqual(tip.race_date, date(2026, 4, 28))
        self.assertEqual(tip.race_time, "14:20")
        self.assertEqual(tip.track, "Southwell")
        self.assertEqual(tip.horse, "English Lady")
        self.assertEqual(tip.stake_units, 10)
        self.assertEqual(tip.stake_total, 10)
        self.assertEqual(tip.advised_odds, 8.50)
        self.assertEqual(tip.bookmaker, "Betfair")

    def test_alert_002_hint_of_the_jungle(self):
        tip = parse_tip(load_fixture("alert_002.txt"), today=TODAY)
        self.assertEqual(tip.tipster, "Northern Form")
        self.assertEqual(tip.race_date, date(2026, 4, 28))
        self.assertEqual(tip.race_time, "14:20")
        self.assertEqual(tip.track, "Southwell")
        self.assertEqual(tip.horse, "Hint Of The Jungle")
        self.assertEqual(tip.advised_odds, 7.50)
        self.assertEqual(tip.bookmaker, "bet365")

    def test_alert_003_annahita(self):
        tip = parse_tip(load_fixture("alert_003.txt"), today=TODAY)
        self.assertEqual(tip.tipster, "Northern Form")
        self.assertEqual(tip.horse, "Annahita")
        self.assertEqual(tip.race_time, "17:18")
        self.assertEqual(tip.track, "Lingfield")
        self.assertEqual(tip.advised_odds, 13.00)
        self.assertEqual(tip.bookmaker, "Paddy Power")

    def test_alert_004_aguellid_different_tipster(self):
        # Different tipster + different bookmaker exercise second-tipster path.
        tip = parse_tip(load_fixture("alert_004.txt"), today=TODAY)
        self.assertEqual(tip.tipster, "Paddock Picks")
        self.assertEqual(tip.race_date, date(2026, 4, 29))
        self.assertEqual(tip.race_time, "14:30")
        self.assertEqual(tip.track, "Punchestown")
        self.assertEqual(tip.horse, "Aguellid")
        self.assertEqual(tip.advised_odds, 8.50)
        self.assertEqual(tip.bookmaker, "888Sport")

    def test_alert_005_catalyse(self):
        tip = parse_tip(load_fixture("alert_005.txt"), today=TODAY)
        self.assertEqual(tip.horse, "Catalyse")
        self.assertEqual(tip.track, "Musselburgh")
        self.assertEqual(tip.race_time, "15:50")
        self.assertEqual(tip.advised_odds, 13.00)
        self.assertEqual(tip.bookmaker, "Paddy Power")

    def test_raw_text_preserves_markdown(self):
        # The Tip stores the original raw text with markdown intact, for audit.
        raw = load_fixture("alert_001.txt")
        tip = parse_tip(raw, today=TODAY)
        self.assertIn("**English Lady**", tip.raw_text)
        self.assertIn("[View Tip]", tip.raw_text)


class EachWayTests(unittest.TestCase):
    """The "(Each way)" suffix on the horse line surfaces as is_each_way=True
    and is stripped from the parsed horse name."""

    def test_alert_006_each_way_detected_and_stripped(self):
        tip = parse_tip(load_fixture("alert_006.txt"), today=TODAY)
        self.assertEqual(tip.tipster, "Paddock Picks")
        self.assertEqual(tip.race_date, date(2026, 5, 5))
        self.assertEqual(tip.race_time, "17:42")
        self.assertEqual(tip.track, "Hereford")
        self.assertEqual(tip.horse, "Edgewell")          # suffix stripped
        self.assertTrue(tip.is_each_way)
        self.assertEqual(tip.stake_units, 1)
        self.assertEqual(tip.stake_total, 1)
        self.assertEqual(tip.advised_odds, 8.00)
        self.assertEqual(tip.bookmaker, "bet365")

    def test_non_each_way_alerts_have_flag_false(self):
        # Regression: existing fixtures that aren't each-way must parse with
        # is_each_way=False. Anchored regex must not false-match.
        for name in ("alert_001.txt", "alert_002.txt", "alert_003.txt",
                     "alert_004.txt", "alert_005.txt"):
            with self.subTest(fixture=name):
                tip = parse_tip(load_fixture(name), today=TODAY)
                self.assertFalse(
                    tip.is_each_way,
                    msg=f"{name} should not be flagged each-way",
                )

    def test_each_way_suffix_case_insensitive(self):
        text = load_fixture("alert_006.txt").replace("(Each way)", "(each way)")
        tip = parse_tip(text, today=TODAY)
        self.assertEqual(tip.horse, "Edgewell")
        self.assertTrue(tip.is_each_way)

    def test_each_way_suffix_extra_whitespace(self):
        text = load_fixture("alert_006.txt").replace("(Each way)", "( Each  way )")
        tip = parse_tip(text, today=TODAY)
        self.assertEqual(tip.horse, "Edgewell")
        self.assertTrue(tip.is_each_way)

    def test_horse_line_with_only_each_way_suffix_raises(self):
        text = load_fixture("alert_006.txt").replace(
            "**Edgewell (Each way)**", "**(Each way)**"
        )
        with self.assertRaises(TipParseError):
            parse_tip(text, today=TODAY)


class MarkdownStrippingTests(unittest.TestCase):
    """Verify the parser handles markdown variants robustly."""

    def test_bold_horse_name_stripped(self):
        # Even if Tipstrr changed which fields are bold, parsing should work.
        text = load_fixture("alert_001.txt").replace(
            "**English Lady**", "English Lady"  # no bold
        )
        tip = parse_tip(text, today=TODAY)
        self.assertEqual(tip.horse, "English Lady")

    def test_link_url_does_not_leak_into_blocks(self):
        # If markdown stripping failed, the URL would end up in some block
        # and break parsing. This is implicitly tested by alert_004 whose
        # SPEEDYBET URL contains square brackets, but make it explicit.
        tip = parse_tip(load_fixture("alert_004.txt"), today=TODAY)
        self.assertNotIn("https", tip.horse)
        self.assertNotIn("[", tip.horse)


class YearInferenceTests(unittest.TestCase):
    """Tipstrr alerts have no year — parser must pick the most plausible one."""

    def test_today(self):
        tip = parse_tip(load_fixture("alert_001.txt"), today=date(2026, 4, 29))
        self.assertEqual(tip.race_date.year, 2026)

    def test_alert_for_yesterday_uses_current_year(self):
        text = load_fixture("alert_001.txt").replace("28 April", "27 April")
        tip = parse_tip(text, today=date(2026, 4, 29))
        self.assertEqual(tip.race_date, date(2026, 4, 27))

    def test_alert_for_distant_past_rolls_to_next_year(self):
        # Parsed in late December for a January race — must roll to next year.
        text = load_fixture("alert_001.txt").replace(
            "Tuesday 28 April", "Friday 2 January"
        )
        tip = parse_tip(text, today=date(2026, 12, 30))
        self.assertEqual(tip.race_date, date(2027, 1, 2))


class FailureModeTests(unittest.TestCase):
    """Malformed input must raise TipParseError, never silently misparse."""

    def test_missing_header_raises(self):
        text = load_fixture("alert_001.txt").replace("NEW TIP ALERT", "WRONG HEADER")
        with self.assertRaises(TipParseError):
            parse_tip(text, today=TODAY)

    def test_bad_odds_format_raises(self):
        text = load_fixture("alert_001.txt").replace(
            "8.50 with Betfair", "abc with Betfair"
        )
        with self.assertRaises(TipParseError):
            parse_tip(text, today=TODAY)

    def test_odds_at_or_below_one_raises(self):
        text = load_fixture("alert_001.txt").replace(
            "8.50 with Betfair", "1.00 with Betfair"
        )
        with self.assertRaises(TipParseError):
            parse_tip(text, today=TODAY)

    def test_invalid_time_raises(self):
        text = load_fixture("alert_001.txt").replace(
            "14:20 Southwell", "25:99 Southwell"
        )
        with self.assertRaises(TipParseError):
            parse_tip(text, today=TODAY)

    def test_unknown_month_raises(self):
        text = load_fixture("alert_001.txt").replace(
            "Tuesday 28 April", "Tuesday 28 Smarch"
        )
        with self.assertRaises(TipParseError):
            parse_tip(text, today=TODAY)


if __name__ == "__main__":
    unittest.main()
