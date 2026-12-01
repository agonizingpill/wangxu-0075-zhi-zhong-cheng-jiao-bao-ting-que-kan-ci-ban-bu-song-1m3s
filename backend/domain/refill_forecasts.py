"""Create dated forecasts, version each one, and recompute after late records.

A forecast is fitted from the kiosk's observed shortages strictly before the
edition day.  Every successful computation is stored as a new version and the
previous current version is marked superseded; it stays queryable with the
score both estimators earned in the backtest at that moment.

Booking or correcting an observed shortage recomputes the current forecasts
whose edition day is later than the changed day.  A failed recomputation leaves
the previous version current.

A new version changes estimator and sample together.  If the observed ledger
changes after the request was taken up, or while it is being replayed, the new
version keeps the estimator already in force and does not switch.
"""
import logging

from psycopg.types.json import Jsonb

from core.errors import DomainError
from core.jobs import enqueue
from domain.editions import acknowledged, edition, kiosk, morning
from domain import weekday_quantiles

log = logging.getLogger(__name__)
SERIES_LIMIT = 180


def _series(conn, code, before):
    return conn.execute(
        """
        SELECT service_day,arrival_block,missing_count FROM archived_shortages
        WHERE kiosk=%s AND service_day<%s ORDER BY service_day DESC,arrival_block LIMIT %s
        """, (code, before, SERIES_LIMIT),
    ).fetchall()


def _digest(conn, code, before):
    return weekday_quantiles.history_digest(_series(conn, code, before))


def _current_estimator(conn, code, issue):
    row = conn.execute(
        "SELECT estimator FROM shortage_forecasts WHERE kiosk=%s AND edition=%s AND status='current'",
        (code, issue),
    ).fetchone()
    return row["estimator"] if row else weekday_quantiles.ORIGINAL_METHOD


def compute(conn, code, issue, pinned=None):
    """Fit one forecast plus its backtest evidence without persisting it."""
    target = edition(conn, issue)
    rows = _series(conn, code, target["publication_day"])
    report = weekday_quantiles.select(rows, target["publication_day"], target["arrival_block"])
    if pinned is not None and report["chosen"] != (None if pinned == weekday_quantiles.ORIGINAL_METHOD else pinned):
        report["decision"] = "history_changed_during_backtest"
        report["chosen"] = None if pinned == weekday_quantiles.ORIGINAL_METHOD else pinned
    fitted = weekday_quantiles.forecast(rows, target["publication_day"], target["arrival_block"], report)
    unresolved = sum(
        row["shortage"] and row["replacement_serial"] is None
        for row in morning(conn, code, issue)
    )
    return {
        "kiosk": code, "edition": issue, "confirmed_unpacked": unresolved,
        "forecast_reserve": min(unresolved, fitted["q90"]),
        **fitted,
        "decision": report["decision"],
        "backtest_scores": report["scores"],
        "history_digest": weekday_quantiles.history_digest(rows),
        "backtest": report,
    }


def publish(conn, code, issue, result):
    """Store ``result`` as the new current version of this kiosk edition."""
    target = edition(conn, issue)
    version = conn.execute(
        "SELECT COALESCE(MAX(version),0)+1 AS next FROM shortage_forecasts WHERE kiosk=%s AND edition=%s",
        (code, issue),
    ).fetchone()["next"]
    conn.execute(
        "UPDATE shortage_forecasts SET status='superseded',superseded_at=now() "
        "WHERE kiosk=%s AND edition=%s AND status='current'", (code, issue),
    )
    stored = {**result, "version": version}
    conn.execute(
        """
        INSERT INTO shortage_forecasts(kiosk,edition,arrival_block,version,status,estimator,
               pool_level,sample_days,q50,q90,history_sha256,history_digest,backtest,result)
        VALUES (%s,%s,%s,%s,'current',%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """,
        (code, issue, target["arrival_block"], version, stored["estimator"],
         stored["pool_level"], stored["days"], stored["q50"], stored["q90"],
         stored["history_sha256"], stored["history_digest"],
         Jsonb(stored["backtest"]), Jsonb(stored)),
    )
    return stored


def analyze(conn, code, issue, expected_digest=None):
    """Worker entry point: lock the kiosk, backtest, and publish a version."""
    kiosk(conn, code, lock=True)
    target = edition(conn, issue)
    if not acknowledged(conn, code, issue):
        raise DomainError(409, "No verified morning count for this kiosk edition")
    start = _digest(conn, code, target["publication_day"])
    pinned = _current_estimator(conn, code, issue)
    result = compute(conn, code, issue)
    if start != _digest(conn, code, target["publication_day"]):
        result = compute(conn, code, issue, pinned=pinned)
    elif expected_digest is not None and expected_digest != start:
        result = compute(conn, code, issue, pinned=pinned)
    return publish(conn, code, issue, result)


def add_history(conn, code, data):
    """Book or correct one observed shortage and recompute affected forecasts."""
    kiosk(conn, code, lock=True)
    previous = conn.execute(
        "SELECT missing_count FROM archived_shortages "
        "WHERE kiosk=%s AND service_day=%s AND arrival_block=%s",
        (code, data.service_day, data.arrival_block),
    ).fetchone()
    row = conn.execute(
        """
        INSERT INTO archived_shortages(kiosk,service_day,arrival_block,missing_count)
        VALUES (%s,%s,%s,%s)
        ON CONFLICT(kiosk,service_day,arrival_block)
        DO UPDATE SET missing_count=EXCLUDED.missing_count RETURNING *
        """, (code, data.service_day, data.arrival_block, data.missing_count),
    ).fetchone()
    if previous is None:
        change = "booked"
    elif previous["missing_count"] != data.missing_count:
        change = "corrected"
    else:
        change = "unchanged"
    recomputed = (recompute(conn, code, data.service_day)
                  if change != "unchanged" else [])
    return {**row, "change": change, "recomputed": recomputed}


def recompute(conn, code, changed_day):
    """Refresh current forecasts for editions later than ``changed_day``."""
    affected = conn.execute(
        """
        SELECT f.edition,f.version
        FROM shortage_forecasts f
        JOIN press_editions e ON e.code=f.edition
        WHERE f.kiosk=%s AND f.status='current' AND e.publication_day>%s
        ORDER BY e.publication_day,f.edition
        """, (code, changed_day),
    ).fetchall()
    outcomes = []
    for item in affected:
        try:
            with conn.transaction():
                result = compute(conn, code, item["edition"])
                stored = publish(conn, code, item["edition"], result)
            outcomes.append({"edition": item["edition"], "status": "recomputed",
                             "previous_version": item["version"], "version": stored["version"],
                             "estimator": stored["estimator"]})
        except Exception as exc:  # a failed refresh must leave the old version current
            if not isinstance(exc, DomainError):
                log.exception("Recomputing %s/%s failed", code, item["edition"])
            outcomes.append({
                "edition": item["edition"], "status": "kept_previous",
                "version": item["version"],
                "detail": exc.detail if isinstance(exc, DomainError) else "Internal calculation error",
            })
    return outcomes


def versions(conn, code, issue):
    kiosk(conn, code)
    edition(conn, issue)
    return conn.execute(
        """
        SELECT id,version,status,estimator,pool_level,sample_days,q50,q90,
               history_sha256,history_digest,backtest->'scores' AS scores,
               backtest->>'decision' AS decision,backtest,result,created_at,superseded_at
        FROM shortage_forecasts WHERE kiosk=%s AND edition=%s ORDER BY version DESC
        """, (code, issue),
    ).fetchall()


def version(conn, code, issue, number):
    kiosk(conn, code)
    edition(conn, issue)
    row = conn.execute(
        "SELECT id,version,status,estimator,pool_level,sample_days,q50,q90,"
        "history_sha256,history_digest,backtest->'scores' AS scores,"
        "backtest->>'decision' AS decision,backtest,result,created_at,superseded_at "
        "FROM shortage_forecasts WHERE kiosk=%s AND edition=%s AND version=%s",
        (code, issue, number),
    ).fetchone()
    if row is None:
        raise DomainError(404, "Forecast version not found")
    return row


def request(conn, code, issue):
    kiosk(conn, code)
    target = edition(conn, issue)
    if not acknowledged(conn, code, issue):
        raise DomainError(409, "No verified morning count for this kiosk edition")
    digest = _digest(conn, code, target["publication_day"])
    return enqueue(conn, "estimate_kiosk_shortfall",
                   {"kiosk": code, "edition": issue, "history_digest": digest})


def scoped_job(conn, job_id, code, issue):
    job = conn.execute("SELECT kind,status,result FROM jobs WHERE id=%s", (job_id,)).fetchone()
    if not job or job["kind"] != "estimate_kiosk_shortfall" or job["status"] != "succeeded":
        raise DomainError(409, "A completed refill estimate is required for the cargo docket")
    if (job["result"]["kiosk"], job["result"]["edition"]) != (code, issue):
        raise DomainError(409, "Refill estimate belongs to a different kiosk or edition")
