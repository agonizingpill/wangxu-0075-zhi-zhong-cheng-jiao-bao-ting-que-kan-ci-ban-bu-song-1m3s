"""HTTP-level checks: auth, morning lock, forecast versions, late-entry replay."""
import os

os.environ.setdefault("SEED_DEMO", "false")

import pytest
from fastapi.testclient import TestClient

import main


@pytest.fixture(scope="module")
def app(database):
    with TestClient(main.app) as client:
        yield client


def token(client, username, password):
    reply = client.post("/auth/login", json={"username": username, "password": password})
    assert reply.status_code == 200, reply.text
    return {"Authorization": f"Bearer {reply.json()['access_token']}"}


def bearer(client):
    return token(client, "operator", "operator-wangxu-demo")


def setup_edition(client, headers, kiosk="CB-STOP", code="SUB-1130"):
    import psycopg

    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
        conn.execute(
            "INSERT INTO morning_manifest(serial,kiosk,edition,crate_ref)"
            " VALUES (%s,%s,%s,'crate') ON CONFLICT (serial) DO NOTHING",
            (f"{kiosk}-91", kiosk, code),
        )
    client.post(f"/kiosks/{kiosk}/editions/{code}/morning", headers=headers,
                json={"count_ref": f"count-{kiosk}-{code}", "received_serials": []})
    client.post(f"/kiosks/{kiosk}/editions/{code}/shortages", headers=headers,
                json={"original_serial": f"{kiosk}-91", "report_ref": f"gap-{kiosk}-{code}"})


def wait_job(client, headers, job_id, tries=40):
    """Run queued jobs in place, as the worker container would."""
    import time

    from core.queue_worker import perform_one

    for _ in range(tries):
        reply = client.get(f"/jobs/{job_id}", headers=headers)
        if reply.json()["status"] != "queued":
            return reply.json()
        perform_one()
        time.sleep(0.05)
    raise AssertionError("worker did not run the forecast")


def test_forecast_requires_token_and_acknowledgement(app):
    headers = bearer(app)
    assert app.get("/kiosks/CB-STOP/editions/SUB-1130/forecast").status_code == 401
    app.post("/kiosks/CB-STOP/editions/SUB-1130/forecast", headers=headers)


def test_worker_publishes_version_and_versions_are_readable(app):
    headers = bearer(app)
    setup_edition(app, headers, kiosk="CB-STOP")
    reply = app.post("/kiosks/CB-STOP/editions/SUB-1130/forecast", headers=headers)
    assert reply.status_code == 202
    job = wait_job(app, headers, reply.json()["id"])
    assert job["status"] == "succeeded", job
    assert job["result"]["version"] == 1
    assert "backtest" in job["result"] and job["result"]["backtest"]["scores"] is not None
    listed = app.get("/kiosks/CB-STOP/editions/SUB-1130/forecast", headers=headers).json()
    assert listed[0]["version"] == 1 and listed[0]["status"] == "current"
    single = app.get("/kiosks/CB-STOP/editions/SUB-1130/forecast/versions/1", headers=headers)
    assert single.status_code == 200
    assert single.json()["backtest"]["scores"] == listed[0]["backtest"]["scores"]
    missing = app.get("/kiosks/CB-STOP/editions/SUB-1130/forecast/versions/99", headers=headers)
    assert missing.status_code == 404


def test_late_history_entry_replays_forecast(app):
    import psycopg

    headers = bearer(app)
    setup_edition(app, headers, kiosk="TR-STOP")
    reply = app.post("/kiosks/TR-STOP/editions/SUB-1130/forecast", headers=headers)
    assert wait_job(app, headers, reply.json()["id"])["status"] == "succeeded"
    admin = token(app, "admin", "admin-wangxu-demo")
    booked = app.post("/kiosks/TR-STOP/shortage-history", headers=admin, json={
        "service_day": "2026-11-23", "arrival_block": "noon", "missing_count": 9})
    assert booked.status_code == 201, booked.text
    assert booked.json()["change"] in {"booked", "corrected"}
    assert any(row["edition"] == "SUB-1130" and row["status"] == "recomputed"
               for row in booked.json()["recomputed"])
    versions = app.get("/kiosks/TR-STOP/editions/SUB-1130/forecast", headers=headers).json()
    assert [row["version"] for row in versions][:2] == [2, 1]
    assert versions[0]["status"] == "current" and versions[1]["status"] == "superseded"
    assert versions[1]["backtest"]["scores"]  # the old version keeps its own scores
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
        total = conn.execute(
            "SELECT COUNT(*) FROM shortage_forecasts WHERE kiosk='TR-STOP' AND status='current'"
        ).fetchone()[0]
    assert total == 1
