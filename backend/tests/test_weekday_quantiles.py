from datetime import date, timedelta

import pytest

from core.errors import DomainError
from domain import weekday_quantiles as wq


def series(start, length, block="dawn", counts=None):
    counts = counts if counts is not None else [i % 5 for i in range(length)]
    return [
        {"service_day": start + timedelta(days=i), "arrival_block": block,
         "missing_count": counts[i]}
        for i in range(length)
    ]


START = date(2026, 9, 1)


def test_sample_only_reads_days_strictly_before_target():
    rows = series(START, 30)
    target = START + timedelta(days=10)
    got = wq.sample(rows, "dawn", target)
    assert got and all(row["service_day"] < target for row in got)
    assert got[0]["service_day"] == target - timedelta(days=1)
    assert len(got) <= wq.WINDOW


def test_sample_weekday_filter_matches_weekday():
    rows = series(START, 200)
    target = START + timedelta(days=150)
    got = wq.sample(rows, "dawn", target, weekday_only=True)
    assert all(row["service_day"].isoweekday() == target.isoweekday() for row in got)
    assert len(got) == wq.WINDOW


def test_sample_ignores_other_blocks():
    rows = series(START, 20) + series(START, 20, block="noon")
    got = wq.sample(rows, "dawn", START + timedelta(days=30))
    assert all(row["arrival_block"] == "dawn" for row in got)


def test_cost_weights_double_underestimate():
    assert wq._cost(3, 4) == 2
    assert wq._cost(3, 7) == 8
    assert wq._cost(5, 4) == 1
    assert wq._cost(5, 0) == 5
    assert wq._cost(4, 4) == 0


def test_backtest_replays_only_the_twelve_recent_days():
    rows = series(START, 80)
    report = wq.backtest(rows, START + timedelta(days=80), "dawn")
    assert report["window_days"] == 12
    days = [entry["service_day"] for entry in report["days"]]
    assert days == sorted(days)
    assert days[0] == str(START + timedelta(days=68))


def test_day_without_six_prior_records_is_not_comparable():
    rows = series(START, 6)
    report = wq.backtest(rows, START + timedelta(days=6), "dawn")
    assert report["comparable_days"] == 0
    assert report["scores"] is None
    assert all(not entry["comparable"] for entry in report["days"])


def test_backtest_predictions_never_use_the_target_day():
    rows = series(START, 60)
    report = wq.backtest(rows, START + timedelta(days=60), "dawn")
    for entry in report["days"]:
        day = date.fromisoformat(entry["service_day"])
        older = [row for row in rows if row["service_day"] < day]
        block = [row for row in older if row["arrival_block"] == "dawn"][:12]
        weekday = [row for row in older if row["arrival_block"] == "dawn"
                   and row["service_day"].isoweekday() == day.isoweekday()][:12]
        if entry["comparable"]:
            assert entry["predicted"][wq.BLOCK_METHOD] == wq.quantiles(block)[1]
            assert entry["predicted"][wq.WEEKDAY_METHOD] == wq.quantiles(weekday)[1]


def test_select_returns_none_when_scores_tie():
    rows = series(START, 60, counts=[2] * 60)
    report = wq.select(rows, START + timedelta(days=60), "dawn")
    assert report["comparable_days"] > 0
    assert report["scores"][wq.WEEKDAY_METHOD] == report["scores"][wq.BLOCK_METHOD]
    assert report["chosen"] is None
    assert report["decision"] == "tie"


def test_select_picks_the_lower_score():
    # Weekday sample is stable at 3; block sample is inflated by recent noise,
    # so weekday q90 underestimates less often and wins.
    counts = [3] * 70
    rows = series(START, 70, counts=counts)
    # Inflate every observed value on days whose weekday differs from target.
    target = START + timedelta(days=70)
    for row in rows:
        if row["service_day"].isoweekday() != target.isoweekday():
            row["missing_count"] = 9
    report = wq.select(rows, target, "dawn")
    assert report["comparable_days"] > 0
    assert report["chosen"] == wq.WEEKDAY_METHOD
    assert report["decision"] == "backtest"


def test_select_falls_back_to_original_when_winner_sample_too_small():
    rows = series(START, 60)
    target = START + timedelta(days=60)
    report = wq.backtest(rows, target, "dawn")
    report["scores"] = {wq.WEEKDAY_METHOD: 0, wq.BLOCK_METHOD: 10}
    report["comparable_days"] = 1
    rows = [row for row in rows if row["service_day"].isoweekday() != target.isoweekday()]
    picked = wq.select(rows, target, "dawn")
    assert picked["chosen"] is None or picked["decision"] != "backtest"
    assert len(wq.sample(rows, "dawn", target, weekday_only=True)) < wq.MIN_RECORDS


def test_original_estimate_keeps_backoff_and_requires_six():
    rows = series(START, 5)
    with pytest.raises(DomainError):
        wq.estimate(rows, START + timedelta(days=5), "dawn")
    many = series(START, 60)
    result = wq.estimate(many, START + timedelta(days=60), "dawn")
    assert result["estimator"] == wq.ORIGINAL_METHOD
    assert result["pool_level"] == "weekday_and_block"


def test_forecast_uses_the_chosen_estimators_sample():
    rows = series(START, 70, counts=[i % 4 for i in range(70)])
    target = START + timedelta(days=70)
    report = wq.select(rows, target, "dawn")
    fitted = wq.forecast(rows, target, "dawn", report)
    if report["chosen"] == wq.BLOCK_METHOD:
        records = wq.sample(rows, "dawn", target)
        assert fitted["estimator"] == wq.BLOCK_METHOD
        assert fitted["q90"] == wq.quantiles(records)[1]
        assert fitted["days"] == len(records)


def test_history_digest_changes_with_correction():
    rows = series(START, 10)
    before = wq.history_digest(rows)
    rows[3] = {**rows[3], "missing_count": rows[3]["missing_count"] + 1}
    assert wq.history_digest(rows) != before
    assert wq.history_digest(list(reversed(rows))) == wq.history_digest(rows)
