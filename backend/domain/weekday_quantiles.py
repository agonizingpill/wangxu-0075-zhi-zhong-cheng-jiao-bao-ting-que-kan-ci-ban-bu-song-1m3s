"""Pick a shortage estimator by replaying recent observed days per kiosk and block.

For each arrival block the twelve most recent observed days before the target
edition are replayed oldest first.  On every replayed day both estimators may
only read records strictly older than that day, and the day is comparable only
when each estimator has at least six records.  A copy short costs two points
and a copy over costs one point.  The lower total wins.  Ties, no comparable
day and an under-populated winning sample keep the original backoff estimator.
"""
from hashlib import sha256
from math import ceil
import json

from core.errors import DomainError

MIN_RECORDS = 6
WINDOW = 12
WEEKDAY_METHOD = "weekday_and_block"
BLOCK_METHOD = "kiosk_block"
ORIGINAL_METHOD = "original_backoff"
UNDERESTIMATE_COST = 2
OVERESTIMATE_COST = 1


def quantiles(records):
    counts = sorted(row["missing_count"] for row in records)
    return counts[ceil(.5 * len(counts)) - 1], counts[ceil(.9 * len(counts)) - 1]


def _serializable(records):
    return [
        {"service_day": str(row["service_day"]), "arrival_block": row["arrival_block"],
         "missing_count": row["missing_count"]}
        for row in records
    ]


def digest(records):
    return sha256(json.dumps(_serializable(records), sort_keys=True).encode()).hexdigest()


def history_digest(rows):
    """Digest of everything a backtest for a kiosk could observe."""
    ordered = sorted(rows, key=lambda row: (row["service_day"], row["arrival_block"]))
    return digest(ordered)


def sample(rows, block, day, weekday_only=False):
    """The latest observed block-day records strictly before ``day``."""
    picked = [
        row for row in rows
        if row["arrival_block"] == block
        and row["service_day"] < day
        and (not weekday_only or row["service_day"].isoweekday() == day.isoweekday())
    ]
    picked.sort(key=lambda row: (row["service_day"], row["arrival_block"]), reverse=True)
    return picked[:WINDOW]


def original_sample(rows, today, block):
    """The original same-kiosk backoff: weekday+block, block, all blocks."""
    weekday = today.isoweekday()
    choices = (
        ("weekday_and_block", [row for row in rows if row["service_day"].isoweekday() == weekday and row["arrival_block"] == block]),
        ("kiosk_block", [row for row in rows if row["arrival_block"] == block]),
        ("kiosk_all_blocks", rows),
    )
    for pooled, records in choices:
        if len(records) >= MIN_RECORDS:
            return pooled, records[:WINDOW]
    raise DomainError(409, "Kiosk needs six observed earlier windows, including explicit zeros")


def estimate(rows, today, block):
    """The original rolling q90 with explicit same-kiosk backoff."""
    pooled, window = original_sample(rows, today, block)
    q50, q90 = quantiles(window)
    return {
        "method": "rolling_pooled_count_quantiles", "estimator": ORIGINAL_METHOD,
        "pool_level": pooled, "days": len(window), "q50": q50, "q90": q90,
        "history_sha256": digest(window),
    }


def summary(records, estimator):
    """Count quantiles and provenance for a backtest-selected sample."""
    q50, q90 = quantiles(records)
    return {
        "method": "rolling_pooled_count_quantiles", "estimator": estimator,
        "pool_level": estimator, "days": len(records), "q50": q50, "q90": q90,
        "history_sha256": digest(records),
    }


def _cost(predicted, actual):
    if actual > predicted:
        return (actual - predicted) * UNDERESTIMATE_COST
    return (predicted - actual) * OVERESTIMATE_COST


def backtest(rows, today, block):
    """Replay the latest twelve observed block-days without looking ahead."""
    targets = sample(rows, block, today)
    scores = {WEEKDAY_METHOD: 0, BLOCK_METHOD: 0}
    days, comparable = [], 0
    for target in sorted(targets, key=lambda row: row["service_day"]):
        day, actual = target["service_day"], target["missing_count"]
        samples = {
            WEEKDAY_METHOD: sample(rows, block, day, weekday_only=True),
            BLOCK_METHOD: sample(rows, block, day),
        }
        entry = {
            "service_day": str(day), "actual": actual,
            "sample_days": {name: len(records) for name, records in samples.items()},
        }
        if min(len(records) for records in samples.values()) < MIN_RECORDS:
            entry.update({"comparable": False, "reason": "both estimators need six earlier records"})
            days.append(entry)
            continue
        predicted = {name: quantiles(records)[1] for name, records in samples.items()}
        cost = {name: _cost(predicted[name], actual) for name in predicted}
        for name in scores:
            scores[name] += cost[name]
        comparable += 1
        entry.update({"comparable": True, "predicted": predicted, "cost": cost})
        days.append(entry)
    return {
        "window_days": len(targets), "comparable_days": comparable,
        "scores": dict(scores) if comparable else None,
        "cost_weights": {"underestimate": UNDERESTIMATE_COST, "overestimate": OVERESTIMATE_COST},
        "days": days,
    }


def select(rows, today, block):
    """Return the backtest evidence and the estimator it selects, if any."""
    report = backtest(rows, today, block)
    chosen, decision = None, "no_comparable_days"
    if report["comparable_days"]:
        low = min(report["scores"], key=report["scores"].get)
        if report["scores"][WEEKDAY_METHOD] == report["scores"][BLOCK_METHOD]:
            decision = "tie"
        elif len(sample(rows, block, today, weekday_only=low == WEEKDAY_METHOD)) < MIN_RECORDS:
            decision = "winner_sample_insufficient"
        else:
            chosen, decision = low, "backtest"
    report.update({"chosen": chosen, "decision": decision})
    return report


def forecast(rows, today, block, report):
    """Fit the selected estimator and its sample, or the original backoff."""
    chosen = report["chosen"]
    if chosen and len(sample(rows, block, today, weekday_only=chosen == WEEKDAY_METHOD)) >= MIN_RECORDS:
        return summary(sample(rows, block, today, weekday_only=chosen == WEEKDAY_METHOD), chosen)
    return estimate(rows, today, block)
