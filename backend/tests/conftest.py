"""Shared fixtures: reset an explicitly provided throwaway test database."""
import os

import pytest

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
# Configure the application before any module captures settings.
os.environ.setdefault("DATABASE_URL", TEST_DATABASE_URL or "postgresql://unset")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:1/0")
os.environ.setdefault("JWT_SECRET", "x" * 40)
os.environ.setdefault("PROJECT_ID", "forecast-test")

PASSWORDS = {"admin": "admin-wangxu-demo", "operator": "operator-wangxu-demo", "viewer": "viewer-wangxu-demo"}


@pytest.fixture(scope="session")
def database():
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL is not configured")
    import psycopg
    from psycopg.rows import dict_row

    from core.bootstrap import migrate
    from core.passwords import encode_password

    with psycopg.connect(TEST_DATABASE_URL, row_factory=dict_row, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
    migrate()
    with psycopg.connect(TEST_DATABASE_URL, row_factory=dict_row, autocommit=True) as conn:
        for role, password in PASSWORDS.items():
            conn.execute(
                "INSERT INTO users(username,password,role) VALUES (%s,%s,%s)",
                (role, encode_password(password), role),
            )
    yield TEST_DATABASE_URL


@pytest.fixture(autouse=True)
def clean(database):
    """Every test starts from the reference kiosks and demo ledger."""
    import psycopg

    from domain.seed import seed
    with psycopg.connect(database, autocommit=True) as conn:
        conn.execute(
            "TRUNCATE shortage_forecasts,archived_shortages,morning_received,"
            "kiosk_shortages,refill_dispatches,refill_receipts,morning_acknowledgements,"
            "morning_manifest,press_editions,jobs,audit_events CASCADE"
        )
        seed(conn)
    yield
