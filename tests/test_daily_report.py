"""Unit tests for src/scripts/daily_report.py."""

from collections import Counter
from datetime import date

from src.scripts.daily_report import (
    format_distribution,
    format_hit_rate,
    parse_csv_for_date,
    parse_logs_for_date,
)


# ---------------------------------------------------------------------------
# format_hit_rate
# ---------------------------------------------------------------------------

def test_hit_rate_returns_na_on_zero_denom():
    assert format_hit_rate(0, 0) == "n/a"


def test_hit_rate_formats_partial_match():
    assert format_hit_rate(8, 10) == "8/10 (80.0%)"


def test_hit_rate_handles_full_match():
    assert format_hit_rate(10, 10) == "10/10 (100.0%)"


# ---------------------------------------------------------------------------
# format_distribution
# ---------------------------------------------------------------------------

def test_distribution_returns_no_data_marker_when_total_zero():
    out = format_distribution(Counter(), 0)
    assert out == ["    (no data)"]


def test_distribution_orders_phases_consistently():
    counts = Counter({
        "MATCHED_PREPLAY": 5,
        "MATCHED_IN_PLAY": 3,
        "NEVER_MATCHED": 1,
        "(unclassified)": 1,
    })
    out = format_distribution(counts, 10)
    assert "MATCHED_PREPLAY" in out[0]
    assert "MATCHED_IN_PLAY" in out[1]
    assert "NEVER_MATCHED" in out[2]
    assert "(unclassified)" in out[3]


def test_distribution_shows_zero_for_missing_phase():
    """Even with no rows in a phase, the line is rendered with 0/0%
    so the report is consistent across days."""
    counts = Counter({"MATCHED_PREPLAY": 10})
    out = format_distribution(counts, 10)
    assert "MATCHED_IN_PLAY" in out[1]
    assert "0.0%" in out[1]
    assert "  0  " in out[1]


# ---------------------------------------------------------------------------
# parse_logs_for_date
# ---------------------------------------------------------------------------

def test_parse_logs_filters_to_target_date():
    log = (
        "2026-05-09 18:00 | INFO | tip_parsed | event_id=abc123 | msg_id=42 "
        "| tipster=TipsterA | date=2026-05-09 | time=21:00 | track=Kempton | "
        "horse=Test | each_way=False | stake=2/4 | advised_odds=5.00 | bookmaker=bet365\n"
        "2026-05-09 18:01 | INFO | tip_parsed | event_id=def456 | msg_id=43 "
        "| tipster=TipsterB | date=2026-05-08 | time=20:00 | track=Other\n"
    )
    metrics = parse_logs_for_date(log, date(2026, 5, 9))
    assert metrics["tips_received"] == 1
    assert metrics["tipster_tips"] == {"TipsterA": 1}


def test_parse_logs_handles_tipster_with_apostrophe():
    """Fast Filly's Picks contains a non-\\w character; ensure regex
    handles it via the explicit ' | date=' anchor."""
    log = (
        "2026-05-09 | INFO | tip_parsed | event_id=abc | msg_id=1 "
        "| tipster=Fast Filly's Picks | date=2026-05-09 | time=21:00\n"
    )
    metrics = parse_logs_for_date(log, date(2026, 5, 9))
    assert metrics["tipster_tips"] == {"Fast Filly's Picks": 1}


def test_parse_logs_counts_decisions_with_matching_event_id():
    log = (
        "2026-05-09 | INFO | tip_parsed | event_id=abc123 | msg_id=1 "
        "| tipster=TipsterA | date=2026-05-09 | time=21:00\n"
        "2026-05-09 | INFO |  decision | tipster=TipsterA | event_id=abc123 "
        "| horse=Foo | bet_type=WIN\n"
    )
    metrics = parse_logs_for_date(log, date(2026, 5, 9))
    assert metrics["tips_received"] == 1
    assert metrics["tips_with_decision"] == 1


def test_parse_logs_decision_for_unknown_event_id_does_not_count():
    """Defensive: a stray decision line whose event_id we never saw
    parsed shouldn't inflate tips_with_decision."""
    log = (
        "2026-05-09 | INFO |  decision | tipster=Stranger | event_id=ghost "
        "| horse=Foo | bet_type=WIN\n"
    )
    metrics = parse_logs_for_date(log, date(2026, 5, 9))
    assert metrics["tips_with_decision"] == 0


def test_parse_logs_anomalies_event_filtered_by_date():
    """Anomalies with event_ids match a parsed tip on the target date."""
    log = (
        "tip_parsed | event_id=abc | msg_id=1 | tipster=A | date=2026-05-09 | track=X\n"
        "tip_parsed | event_id=xyz | msg_id=2 | tipster=B | date=2026-05-08 | track=Y\n"
        "market_not_found | event_id=abc | horse=Foo\n"   # counted (target date)
        "market_not_found | event_id=xyz | horse=Bar\n"   # not counted (other date)
    )
    metrics = parse_logs_for_date(log, date(2026, 5, 9))
    assert metrics["anomalies"]["market_not_found"] == 1


def test_parse_logs_global_anomalies_counted():
    log = (
        "2026-05-09 | ERROR | parse_failed | msg_id=99 | error=foo\n"
        "2026-05-09 | ERROR | catchup_parse_failed | msg_id=98 | error=bar\n"
        "Traceback (most recent call last):\n"
    )
    metrics = parse_logs_for_date(log, date(2026, 5, 9))
    assert metrics["anomalies"]["parse_failures"] == 2
    assert metrics["anomalies"]["tracebacks"] == 1


def test_parse_logs_returns_zero_state_on_empty_input():
    metrics = parse_logs_for_date("", date(2026, 5, 9))
    assert metrics["tips_received"] == 0
    assert metrics["tips_with_decision"] == 0
    assert metrics["tipster_tips"] == {}
    assert all(v == 0 for v in metrics["anomalies"].values())


# ---------------------------------------------------------------------------
# parse_csv_for_date
# ---------------------------------------------------------------------------

_HEADER = (
    "timestamp_utc,tipster,race_date,race_time,track,horse,bet_type,"
    "advised_odds,placement_odds,betfair_back_odds,stake_aud,stake_currency,market_id,"
    "selection_id,persistence,decision,reason,match_status,classified_at_utc"
)


def _csv_row(race_date: str, tipster: str = "TestTipster",
             stake: str = "2.0", match_status: str = "",
             classified: str = "") -> str:
    return (
        f"2026-05-09T18:00:00+00:00,{tipster},{race_date},21:00,Kempton,Horse,"
        f"WIN,5.0,5.0,5.5,{stake},AUD,1.234,567,KEEP_IN_PLAY,PLACE,reason,"
        f"{match_status},{classified}"
    )


def test_parse_csv_filters_by_race_date():
    csv_text = "\n".join([
        _HEADER,
        _csv_row("2026-05-09", match_status="MATCHED_PREPLAY",
                 classified="2026-05-09T22:00:00+00:00"),
        _csv_row("2026-05-08"),
    ])
    metrics = parse_csv_for_date(csv_text, date(2026, 5, 9))
    assert metrics["rows"] == 1
    assert metrics["match_status"]["MATCHED_PREPLAY"] == 1
    assert metrics["stake_total"] == 2.0


def test_parse_csv_unclassified_rows_bucket():
    csv_text = "\n".join([
        _HEADER,
        _csv_row("2026-05-09"),
        _csv_row("2026-05-09", tipster="OtherTipster"),
    ])
    metrics = parse_csv_for_date(csv_text, date(2026, 5, 9))
    assert metrics["rows"] == 2
    assert metrics["match_status"]["(unclassified)"] == 2
    assert metrics["stake_total"] == 4.0


def test_parse_csv_returns_zero_state_when_no_rows_for_date():
    csv_text = "\n".join([_HEADER, _csv_row("2026-05-08")])
    metrics = parse_csv_for_date(csv_text, date(2026, 5, 9))
    assert metrics["rows"] == 0
    assert metrics["stake_total"] == 0.0
    assert len(metrics["match_status"]) == 0
