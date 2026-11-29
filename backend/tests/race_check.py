"""Real cross-connection concurrency check for final-signature capacity races.

Two transactions hold each agreement's penultimate state, then both finalise at
the same time on separate connections. Only one may occupy the single basket.
"""
import os
import threading

os.environ["DATABASE_URL"] = "postgresql:///wangxu?host=%2Ftmp%2Fpgtest&port=17999&user=wangxu"
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("PROJECT_ID", "wangxu-test")
os.environ.setdefault("JWT_SECRET", "test-secret-test-secret-test-secret-0123456789")

import psycopg
from psycopg.rows import dict_row

from core.config import DATABASE_URL
from core.errors import DomainError
from domain import shared_reserves

# Reuse pytest fixtures' data builders through the test module.
from conftest import RISE_A, RISE_B, TARGET, auth, create_machine, create_stop
from fastapi.testclient import TestClient
from main import app

client = TestClient(app)
tokens = {}
for role in ("admin", "operator", "viewer"):
    tokens[role] = client.post(
        "/auth/login", json={"username": role, "password": f"pw-{role}"}
    ).json()["access_token"]

with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
    conn.execute(
        """
        TRUNCATE shared_reserve_parties, shared_reserve_agreements,
            backup_machine_shift_usage, backup_machines,
            station_quotas, quota_plans, wash_estimates, jobs,
            wash_stations, wash_days, tour_stops RESTART IDENTITY CASCADE
        """
    )
    conn.commit()

p1 = (create_stop(client, tokens, "RACE-A1", RISE_A),
      create_stop(client, tokens, "RACE-B1", RISE_B))
p2 = (create_stop(client, tokens, "RACE-A2", RISE_A),
      create_stop(client, tokens, "RACE-B2", RISE_B))
machine = create_machine(client, tokens, "M-RACE", batch=10, minutes=30, shift=30)
ag1 = client.post("/shared-reserve-agreements", headers=auth(tokens, "operator"),
                  json={"backup_machine_id": machine["id"], "stop_ids": list(p1),
                        "target_on": TARGET.isoformat()}).json()["agreement"]["id"]
ag2 = client.post("/shared-reserve-agreements", headers=auth(tokens, "operator"),
                  json={"backup_machine_id": machine["id"], "stop_ids": list(p2),
                        "target_on": TARGET.isoformat()}).json()["agreement"]["id"]

# First signature on each agreement so the next sign() call finalises.
client.post(f"/shared-reserve-agreements/{ag1}/signatures",
            headers=auth(tokens, "operator"), json={"stop_id": p1[0]})
client.post(f"/shared-reserve-agreements/{ag2}/signatures",
            headers=auth(tokens, "operator"), json={"stop_id": p2[0]})

barrier = threading.Barrier(2)
outcomes = []


def finalise(agreement_id, stop_id):
    with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
        try:
            barrier.wait()
            shared_reserves.sign(conn, agreement_id, stop_id, 1)
            conn.commit()
            outcomes.append(("ok", agreement_id))
        except DomainError as exc:
            conn.rollback()
            outcomes.append((f"blocked:{exc.status}", agreement_id))


threads = [
    threading.Thread(target=finalise, args=(ag1, p1[1])),
    threading.Thread(target=finalise, args=(ag2, p2[1])),
]
for t in threads:
    t.start()
for t in threads:
    t.join()

print("outcomes:", sorted(outcomes))
with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
    usage = conn.execute("SELECT used_minutes FROM backup_machine_shift_usage").fetchall()
    statuses = conn.execute(
        "SELECT id,status FROM shared_reserve_agreements ORDER BY id"
    ).fetchall()
print("usage rows:", usage)
print("statuses:", statuses)

assert sorted(o[0] for o in outcomes) == ["blocked:409", "ok"], outcomes
assert sum(r["used_minutes"] for r in usage) == 30
assert sorted(r["status"] for r in statuses) == ["pending", "signed"]
print("RACE_OK")
