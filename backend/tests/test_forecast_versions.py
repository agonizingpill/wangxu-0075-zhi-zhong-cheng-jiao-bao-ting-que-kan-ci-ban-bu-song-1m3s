"""Integration test: versioned forecasts backed by the replay selection."""
from datetime import date, timedelta

import pytest
import psycopg
from psycopg.rows import dict_row

from core.errors import DomainError
from domain import refill_forecasts as rf
from domain import weekday_quantiles as wq


@pytest.fixture()
def conn(database, monkeypatch):
    with psycopg.connect(database, row_factory=dict_row) as connection:
        yield connection
        connection.rollback()


def book(conn, kiosk, start, length, block="dawn", counts=None):
    counts = counts or [i % 5 for i in range(length)]
    for i in range(length):
        conn.execute(
            "INSERT INTO archived_shortages(kiosk,service_day,arrival_block,missing_count)"
            " VALUES (%s,%s,%s,%s) ON CONFLICT (kiosk,service_day,arrival_block)"
            " DO UPDATE SET missing_count=EXCLUDED.missing_count",
            (kiosk, start + timedelta(days=i), block, counts[i]),
        )
    conn.commit()


def make_edition(conn, code, day, block="dawn"):
    conn.execute(
        "INSERT INTO press_editions(code,publication,publication_day,arrival_block)"
        " VALUES (%s,%s,%s,%s) ON CONFLICT (code) DO UPDATE SET publication_day=EXCLUDED.publication_day",
        (code, f"Edition {code}", day, block),
    )
    conn.commit()


def acknowledge(conn, kiosk, edition):
    conn.execute(
        "INSERT INTO morning_acknowledgements(kiosk,edition,count_ref,actual_count,acknowledged_by)"
        " VALUES (%s,%s,%s,0,'operator') ON CONFLICT (kiosk,edition) DO NOTHING",
        (kiosk, edition, f"ref-{kiosk}-{edition}"),
    )
    conn.commit()


START = date(2026, 9, 1)


def test_forecast_is_versioned_and_old_result_stays_readable(conn):
    book(conn, "CB-STOP", START, 70, counts=[3] * 70)
    make_edition(conn, "D-A", START + timedelta(days=70))
    acknowledge(conn, "CB-STOP", "D-A")
    first = rf.analyze(conn, "CB-STOP", "D-A")
    conn.commit()
    assert first["version"] == 1
    second = rf.analyze(conn, "CB-STOP", "D-A")
    conn.commit()
    assert second["version"] == 2
    rows = rf.versions(conn, "CB-STOP", "D-A")
    assert [(r["version"], r["status"]) for r in rows] == [(2, "current"), (1, "superseded")]
    old = rf.version(conn, "CB-STOP", "D-A", 1)
    assert old["backtest"]["scores"] == rows[1]["backtest"]["scores"]
    assert old["q90"] == rows[1]["q90"]


def test_late_record_recomputes_later_editions_but_keeps_old_version(conn):
    book(conn, "CB-STOP", START, 70, counts=[3] * 70)
    make_edition(conn, "D-A", START + timedelta(days=70))
    acknowledge(conn, "CB-STOP", "D-A")
    rf.analyze(conn, "CB-STOP", "D-A")
    conn.commit()
    # An edition whose day precedes the late record must not be touched.
    make_edition(conn, "D-EARLY", START + timedelta(days=10))
    acknowledge(conn, "CB-STOP", "D-EARLY")
    rf.analyze(conn, "CB-STOP", "D-EARLY")
    conn.commit()
    result = rf.add_history(conn, "CB-STOP", type("D", (), {
        "service_day": START + timedelta(days=69), "arrival_block": "dawn",
        "missing_count": 9,
    })())
    conn.commit()
    assert result["change"] == "corrected"
    outcomes = {row["edition"]: row for row in result["recomputed"]}
    assert outcomes["D-A"]["status"] == "recomputed"
    assert "D-EARLY" not in outcomes
    versions = rf.versions(conn, "CB-STOP", "D-A")
    assert versions[0]["version"] == 2 and versions[0]["status"] == "current"
    assert versions[1]["version"] == 1 and versions[1]["status"] == "superseded"


def test_failed_recompute_keeps_previous_version_current(conn, monkeypatch):
    book(conn, "CB-STOP", START, 70, counts=[3] * 70)
    make_edition(conn, "D-A", START + timedelta(days=70))
    acknowledge(conn, "CB-STOP", "D-A")
    rf.analyze(conn, "CB-STOP", "D-A")
    conn.commit()

    def boom(*_args, **_kwargs):
        raise DomainError(409, "cannot fit")

    monkeypatch.setattr(rf, "compute", boom)
    result = rf.add_history(conn, "CB-STOP", type("D", (), {
        "service_day": START + timedelta(days=69), "arrival_block": "dawn",
        "missing_count": 9,
    })())
    assert result["recomputed"][0]["status"] == "kept_previous"
    current = rf.version(conn, "CB-STOP", "D-A", 1)
    assert current["status"] == "current"
    assert len(rf.versions(conn, "CB-STOP", "D-A")) == 1


def test_unchanged_booking_does_not_recompute(conn):
    book(conn, "CB-STOP", START, 70, counts=[3] * 70)
    make_edition(conn, "D-A", START + timedelta(days=70))
    acknowledge(conn, "CB-STOP", "D-A")
    rf.analyze(conn, "CB-STOP", "D-A")
    conn.commit()
    result = rf.add_history(conn, "CB-STOP", type("D", (), {
        "service_day": START + timedelta(days=69), "arrival_block": "dawn",
        "missing_count": 3,
    })())
    assert result["change"] == "unchanged"
    assert result["recomputed"] == []
    assert len(rf.versions(conn, "CB-STOP", "D-A")) == 1


def test_history_digest_mismatch_keeps_current_estimator(conn):
    book(conn, "CB-STOP", START, 70, counts=[3] * 70)
    make_edition(conn, "D-A", START + timedelta(days=70))
    acknowledge(conn, "CB-STOP", "D-A")
    first = rf.analyze(conn, "CB-STOP", "D-A")
    conn.commit()
    # Simulate a record that landed after the request snapshot was taken.
    book(conn, "CB-STOP", START, 70, counts=[3] * 69 + [7])
    second = rf.analyze(conn, "CB-STOP", "D-A", expected_digest="stale")
    conn.commit()
    assert second["version"] == 2
    assert second["estimator"] == first["estimator"]
    assert second["history_digest"] == wq.history_digest(
        rf._series(conn, "CB-STOP", START + timedelta(days=70)))
    assert second["history_digest"] != first["history_digest"]


def test_pinned_computation_keeps_estimator_but_refreshes_sample(conn):
    book(conn, "CB-STOP", START, 70, counts=list(range(70)))
    make_edition(conn, "D-A", START + timedelta(days=70))
    acknowledge(conn, "CB-STOP", "D-A")
    free = rf.compute(conn, "CB-STOP", "D-A")
    pinned = rf.compute(conn, "CB-STOP", "D-A", pinned=wq.WEEKDAY_METHOD)
    assert pinned["estimator"] == wq.WEEKDAY_METHOD
    assert pinned["backtest"]["chosen"] == wq.WEEKDAY_METHOD
    if free["estimator"] != wq.WEEKDAY_METHOD:
        assert pinned["backtest"]["decision"] == "history_changed_during_backtest"
        assert free["backtest"]["decision"] == "backtest"


def test_request_requires_acknowledgement_and_records_digest(conn):
    book(conn, "CB-STOP", START, 10)
    make_edition(conn, "D-A", START + timedelta(days=10))
    with pytest.raises(DomainError):
        rf.request(conn, "CB-STOP", "D-A")
    acknowledge(conn, "CB-STOP", "D-A")
    job = rf.request(conn, "CB-STOP", "D-A")
    assert job["kind"] == "estimate_kiosk_shortfall"
    payload = conn.execute("SELECT payload FROM jobs WHERE id=%s", (job["id"],)).fetchone()["payload"]
    assert payload["kiosk"] == "CB-STOP" and payload["history_digest"]
