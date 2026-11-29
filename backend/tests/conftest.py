import os

# A reachable PostgreSQL is required; override DATABASE_URL for other environments.
os.environ.setdefault(
    "DATABASE_URL", "postgresql:///wangxu?host=%2Ftmp%2Fpgtest&port=17999&user=wangxu"
)
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("PROJECT_ID", "wangxu-test")
os.environ.setdefault("JWT_SECRET", "test-secret-test-secret-test-secret-0123456789")

from datetime import date, timedelta

import itertools

import pytest
from fastapi.testclient import TestClient

from core.db import transaction
from core.passwords import encode_password
from domain import calendars, forecasts, stations, tasks
from domain.contracts import Station, Stop, WashDay
from main import app

_SEQ = itertools.count(1)


def unique(code):
    return f"{code}-{next(_SEQ):03d}"

START = date(2026, 11, 1)
END = date(2026, 11, 20)
TARGET = date(2026, 11, 18)
CLOSURES = {4: "墙体转场", 15: "体育馆闭馆"}

RISE_A = {1: 20, 2: 24, 3: 28, 5: 30, 6: 32, 7: 30, 8: 31, 9: 34, 10: 33,
          11: 35, 12: 36, 13: 40, 14: 38, 16: 42, 17: 45}
RISE_B = {1: 18, 2: 22, 3: 26, 5: 28, 6: 30, 7: 31, 8: 30, 9: 32, 10: 35,
          11: 33, 12: 34, 13: 38, 14: 41, 16: 39, 17: 44}
STEEP = {1: 60, 2: 58, 3: 56, 5: 44, 6: 52, 7: 50, 8: 48, 9: 46, 10: 44,
         11: 42, 12: 40, 13: 38, 14: 36, 16: 34, 17: 32}


@pytest.fixture(scope="session")
def client():
    return TestClient(app)


@pytest.fixture(autouse=True)
def clean_database():
    with transaction() as conn:
        conn.execute(
            """
            TRUNCATE
                shared_reserve_parties, shared_reserve_agreements,
                backup_machine_shift_usage, backup_machines,
                station_quotas, quota_plans, wash_estimates, jobs,
                wash_stations, wash_days, tour_stops, audit_events
            RESTART IDENTITY CASCADE
            """
        )
    yield


@pytest.fixture(scope="session")
def tokens(client):
    with transaction() as conn:
        for role in ("admin", "operator", "viewer"):
            exists = conn.execute("SELECT 1 FROM users WHERE username=%s", (role,)).fetchone()
            if not exists:
                conn.execute(
                    "INSERT INTO users(username,password,role) VALUES (%s,%s,%s)",
                    (role, encode_password(f"pw-{role}"), role),
                )
    out = {}
    for role in ("admin", "operator", "viewer"):
        resp = client.post("/auth/login", json={"username": role, "password": f"pw-{role}"})
        assert resp.status_code == 200, resp.text
        out[role] = resp.json()["access_token"]
    return out


def auth(tokens, role):
    return {"Authorization": f"Bearer {tokens[role]}"}


def create_stop(client, tokens, code, counts, *, starts=START, ends=END):
    resp = client.post("/stops", headers=auth(tokens, "operator"), json={
        "stop_code": unique(code), "venue": f"场馆-{code}", "starts_on": starts.isoformat(),
        "ends_on": ends.isoformat(),
    })
    assert resp.status_code == 201, resp.text
    stop_id = resp.json()["id"]
    d = starts
    while d <= ends:
        note = CLOSURES.get(d.day) if (START <= d <= END) else None
        form = WashDay(is_open=note is None, closure_note=note)
        with transaction() as conn:
            calendars.add_day(conn, stop_id, d, form, seed=True, received=counts.get(d.day))
        d += timedelta(days=1)
    return stop_id


def add_station(stop_id, code, batch, minutes, shift):
    with transaction() as conn:
        return stations.add_station(
            conn, stop_id,
            Station(station_code=code, sleeve_batch_size=batch,
                    minutes_per_batch=minutes, shift_minutes=shift),
            seed=True,
        )


def create_machine(client, tokens, code, *, batch=10, minutes=30, shift=120):
    resp = client.post("/backup-machines", headers=auth(tokens, "admin"), json={
        "machine_code": unique(code), "sleeve_batch_size": batch, "minutes_per_batch": minutes,
        "shift_minutes": shift,
    })
    assert resp.status_code == 201, resp.text
    return resp.json()


def finish_forecast(stop_id, target_on=TARGET):
    """Request the estimate and run its job inline, mirroring the queue worker."""
    from psycopg.types.json import Jsonb

    with transaction() as conn:
        forecasts.request_forecast(conn, stop_id, target_on)
        jobs = conn.execute(
            "SELECT id,kind,payload FROM jobs WHERE status='queued' ORDER BY id"
        ).fetchall()
        for job in jobs:
            result = tasks.run(conn, job["kind"], job["payload"])
            conn.execute(
                "UPDATE jobs SET status='succeeded', result=%s, completed_at=now() WHERE id=%s",
                (Jsonb(result), job["id"]),
            )
        return conn.execute(
            "SELECT id,result FROM wash_estimates WHERE stop_id=%s AND target_on=%s",
            (stop_id, target_on),
        ).fetchone()


@pytest.fixture
def rise_pair(client, tokens):
    a = create_stop(client, tokens, "RISE-A", RISE_A)
    b = create_stop(client, tokens, "RISE-B", RISE_B)
    return a, b


@pytest.fixture
def steep_pair(client, tokens):
    a = create_stop(client, tokens, "STEEP-A", STEEP)
    b = create_stop(client, tokens, "STEEP-B", STEEP)
    return a, b
