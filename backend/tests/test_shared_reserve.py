import threading
from datetime import date
from math import ceil

from conftest import END, RISE_A, RISE_B, TARGET, add_station, auth, create_machine, create_stop, finish_forecast
from core.db import transaction
from domain import backup_machines
from domain.shared_reserves import BACKTEST_DAYS


def open_agreement(client, tokens, machine_id, stop_ids, target=TARGET):
    return client.post(
        "/shared-reserve-agreements",
        headers=auth(tokens, "operator"),
        json={"backup_machine_id": machine_id, "stop_ids": stop_ids,
              "target_on": target.isoformat()},
    )


def sign(client, tokens, agreement_id, stop_id):
    return client.post(
        f"/shared-reserve-agreements/{agreement_id}/signatures",
        headers=auth(tokens, "operator"),
        json={"stop_id": stop_id},
    )


def test_backtest_reserve_and_dates(client, tokens, rise_pair):
    a, b = rise_pair
    machine = create_machine(client, tokens, "M-HAPPY")
    resp = open_agreement(client, tokens, machine["id"], [a, b])
    assert resp.status_code == 201, resp.text
    body = resp.json()
    agreement = body["agreement"]
    backtest = agreement["backtest"]
    assert backtest["backtest_days"] == ["2026-11-14", "2026-11-16", "2026-11-17"]
    assert len(backtest["days"]) == BACKTEST_DAYS
    assert agreement["reserve_sleeves"] == 10
    # 10 sleeves on a batch-10 machine fit one 30-minute basket.
    assert agreement["reserved_minutes"] == 30
    assert agreement["status"] == "pending"
    assert [p["is_signed"] for p in body["parties"]] == [False, False]


def test_missing_common_day_blocks_agreement(client, tokens, rise_pair):
    a, _b = rise_pair
    late = create_stop(
        client, tokens, "LATE",
        {d: v for d, v in RISE_B.items() if d >= 15},
        starts=date(2026, 11, 15), ends=END,
    )
    machine = create_machine(client, tokens, "M-LATE")
    resp = open_agreement(client, tokens, machine["id"], [a, late])
    assert resp.status_code == 409
    with transaction() as conn:
        assert conn.execute("SELECT count(*) c FROM shared_reserve_agreements").fetchone()["c"] == 0
        assert conn.execute("SELECT count(*) c FROM shared_reserve_parties").fetchone()["c"] == 0


def test_missing_ledger_page_blocks_agreement(client, tokens, rise_pair):
    # A gap deeper in the calendar (outside the three most recent common days)
    # still blocks the agreement because each backtest needs an unbroken ledger.
    a, b = rise_pair
    with transaction() as conn:
        conn.execute(
            "DELETE FROM wash_days WHERE stop_id=%s AND work_on='2026-11-10'", (a,)
        )
    machine = create_machine(client, tokens, "M-GAP")
    resp = open_agreement(client, tokens, machine["id"], [a, b])
    assert resp.status_code == 409
    assert "2026-11-10" in resp.json()["detail"]
    with transaction() as conn:
        assert conn.execute("SELECT count(*) c FROM shared_reserve_agreements").fetchone()["c"] == 0


def test_zero_reserve_when_no_positive_gap(client, tokens, steep_pair):
    a, b = steep_pair
    machine = create_machine(client, tokens, "M-ZERO")
    resp = open_agreement(client, tokens, machine["id"], [a, b])
    assert resp.status_code == 201, resp.text
    agreement_id = resp.json()["agreement"]["id"]
    assert resp.json()["agreement"]["reserve_sleeves"] == 0
    assert resp.json()["agreement"]["reserved_minutes"] == 0

    assert sign(client, tokens, agreement_id, a).json()["agreement"]["status"] == "pending"
    signed = sign(client, tokens, agreement_id, b)
    assert signed.json()["agreement"]["status"] == "signed"
    # A zero reserve never writes a shift-usage row.
    usage = client.get(
        f"/backup-machines/{machine['id']}/shift-usage",
        headers=auth(tokens, "viewer"),
        params={"target_on": TARGET.isoformat()},
    )
    assert usage.json()["used_minutes"] == 0
    listing = client.get(f"/backup-machines/{machine['id']}/shift-usage",
                         headers=auth(tokens, "viewer")).json()["items"]
    assert listing == []


def test_dual_signature_occupies_minutes_and_is_idempotent(client, tokens, rise_pair):
    a, b = rise_pair
    machine = create_machine(client, tokens, "M-SIGN")
    agreement_id = open_agreement(client, tokens, machine["id"], [a, b]).json()["agreement"]["id"]

    first = sign(client, tokens, agreement_id, a)
    assert first.json()["agreement"]["status"] == "pending"
    with transaction() as conn:
        assert backup_machines.usage(conn, machine["id"], TARGET) is None

    second = sign(client, tokens, agreement_id, b)
    assert second.json()["agreement"]["status"] == "signed"
    assert second.json()["machine_usage"]["used_minutes"] == 30
    assert second.json()["machine_usage"]["available_minutes"] == 90

    # Repeated signatures by either stop must not deduct shift minutes again.
    for stopper in (a, b):
        again = sign(client, tokens, agreement_id, stopper)
        assert again.status_code == 200
        assert again.json()["machine_usage"]["used_minutes"] == 30
    usage = client.get(
        f"/backup-machines/{machine['id']}/shift-usage",
        headers=auth(tokens, "viewer"),
        params={"target_on": TARGET.isoformat()},
    ).json()
    assert usage["used_minutes"] == 30


def test_one_shared_reserve_per_stop_per_day(client, tokens, rise_pair):
    a, b = rise_pair
    first_machine = create_machine(client, tokens, "M-UNIQUE-1")
    other_machine = create_machine(client, tokens, "M-UNIQUE-2")
    assert open_agreement(client, tokens, first_machine["id"], [a, b]).status_code == 201
    duplicate = open_agreement(client, tokens, other_machine["id"], [b, a])
    assert duplicate.status_code == 409


def test_shift_shortfall_blocks_both_stops(client, tokens):
    # Two distinct stop pairs reserve the same machine for the same day.
    # The machine has one basket per shift, so the second pair's final signature
    # fails and neither of its stops occupies any backup capacity.
    first_a = create_stop(client, tokens, "CAP-A1", RISE_A)
    first_b = create_stop(client, tokens, "CAP-B1", RISE_B)
    second_a = create_stop(client, tokens, "CAP-A2", RISE_A)
    second_b = create_stop(client, tokens, "CAP-B2", RISE_B)
    machine = create_machine(client, tokens, "M-CAP", batch=10, minutes=30, shift=30)

    first_id = open_agreement(client, tokens, machine["id"], [first_a, first_b]).json()["agreement"]["id"]
    sign(client, tokens, first_id, first_a)
    sign(client, tokens, first_id, first_b)

    second_id = open_agreement(
        client, tokens, machine["id"], [second_a, second_b]
    ).json()["agreement"]["id"]
    sign(client, tokens, second_id, second_a)
    blocked = sign(client, tokens, second_id, second_b)
    assert blocked.status_code == 409

    detail = client.get(f"/shared-reserve-agreements/{second_id}",
                        headers=auth(tokens, "viewer")).json()
    assert detail["agreement"]["status"] == "pending"
    assert {p["stop_id"]: p["is_signed"] for p in detail["parties"]} == {
        second_a: True, second_b: False,
    }
    # Only the first agreement ever occupied the machine for the target day.
    usage = client.get(
        f"/backup-machines/{machine['id']}/shift-usage",
        headers=auth(tokens, "viewer"), params={"target_on": TARGET.isoformat()},
    ).json()
    assert usage["used_minutes"] == 30
    with transaction() as conn:
        rows = conn.execute(
            "SELECT count(*) c FROM shared_reserve_agreements WHERE status='signed'"
        ).fetchone()
        assert rows["c"] == 1


def test_concurrent_final_signatures_serialise_on_machine(client, tokens):
    pair_one = (
        create_stop(client, tokens, "CC-A1", RISE_A),
        create_stop(client, tokens, "CC-B1", RISE_B),
    )
    pair_two = (
        create_stop(client, tokens, "CC-A2", RISE_A),
        create_stop(client, tokens, "CC-B2", RISE_B),
    )
    machine = create_machine(client, tokens, "M-CONC", batch=10, minutes=30, shift=30)
    first_id = open_agreement(client, tokens, machine["id"], list(pair_one)).json()["agreement"]["id"]
    second_id = open_agreement(
        client, tokens, machine["id"], list(pair_two)
    ).json()["agreement"]["id"]
    # Both agreements already hold one signature, so the next call finalises each.
    sign(client, tokens, first_id, pair_one[0])
    sign(client, tokens, second_id, pair_two[0])

    results = {}

    def finalise(name, agreement_id, stop_id):
        results[name] = sign(client, tokens, agreement_id, stop_id).status_code

    threads = [
        threading.Thread(target=finalise, args=("first", first_id, pair_one[1])),
        threading.Thread(target=finalise, args=("second", second_id, pair_two[1])),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results.values()) == [200, 409]
    with transaction() as conn:
        rows = conn.execute("SELECT used_minutes FROM backup_machine_shift_usage").fetchall()
        assert sum(row["used_minutes"] for row in rows) == 30
        signed = conn.execute(
            "SELECT count(*) c FROM shared_reserve_agreements WHERE status='signed'"
        ).fetchone()["c"]
        assert signed == 1


def test_quota_plans_only_schedule_forecast_after_signing(client, tokens):
    # Two stops with identical ledgers: one signs a shared reserve, the other does not.
    signed_a = create_stop(client, tokens, "Q-SA", RISE_A)
    signed_b = create_stop(client, tokens, "Q-SB", RISE_B)
    plain_stop = create_stop(client, tokens, "Q-PLAIN", RISE_A)
    machine = create_machine(client, tokens, "M-QUOTA")
    add_station(signed_a, "SA-RACK", batch=8, minutes=26, shift=300)
    add_station(plain_stop, "PLAIN-RACK", batch=8, minutes=26, shift=300)

    estimate = finish_forecast(plain_stop)
    predicted = ceil(float(estimate["result"]["predicted_sleeves"]))
    recommended = estimate["result"]["recommended_sleeves"]
    assert recommended > predicted

    # Without a shared reserve the plan still requires forecast plus model reserve.
    plan_before = client.post("/quota-plans", headers=auth(tokens, "operator"),
                              json={"estimate_id": estimate["id"]})
    assert plan_before.status_code == 201, plan_before.text
    assert plan_before.json()["plan"]["required_sleeves"] == recommended
    assert plan_before.json()["shared_reserve"] is None

    # Once both stops sign, the shared backup reserve covers the model reserve.
    agreement_id = open_agreement(client, tokens, machine["id"], [signed_a, signed_b]).json()["agreement"]["id"]
    sign(client, tokens, agreement_id, signed_a)
    signed = sign(client, tokens, agreement_id, signed_b)
    assert signed.json()["agreement"]["status"] == "signed"

    covered_estimate = finish_forecast(signed_a)
    plan_after = client.post("/quota-plans", headers=auth(tokens, "operator"),
                             json={"estimate_id": covered_estimate["id"]})
    assert plan_after.status_code == 201, plan_after.text
    expected = ceil(float(covered_estimate["result"]["predicted_sleeves"]))
    assert expected == predicted
    assert plan_after.json()["plan"]["required_sleeves"] == expected
    assert plan_after.json()["shared_reserve"]["reserve_sleeves"] == 10


def test_viewer_cannot_create_or_sign(client, tokens, rise_pair):
    a, b = rise_pair
    machine = create_machine(client, tokens, "M-RBAC")
    denied = client.post(
        "/backup-machines",
        headers=auth(tokens, "viewer"),
        json={"machine_code": "NOPE", "sleeve_batch_size": 10,
              "minutes_per_batch": 30, "shift_minutes": 120},
    )
    assert denied.status_code == 403
    agreement_id = open_agreement(client, tokens, machine["id"], [a, b]).json()["agreement"]["id"]
    denied_sign = client.post(
        f"/shared-reserve-agreements/{agreement_id}/signatures",
        headers=auth(tokens, "viewer"), json={"stop_id": a},
    )
    assert denied_sign.status_code == 403


def test_baskets_round_up_to_whole_baskets():
    machine_row = {"sleeve_batch_size": 8, "minutes_per_batch": 26, "shift_minutes": 100}
    assert backup_machines.baskets_for_sleeves(machine_row, 0) == 0
    assert backup_machines.baskets_for_sleeves(machine_row, 1) == 26
    assert backup_machines.baskets_for_sleeves(machine_row, 8) == 26
    assert backup_machines.baskets_for_sleeves(machine_row, 9) == 52


def test_agreement_listing_exposes_backtest_dates(client, tokens, rise_pair):
    a, b = rise_pair
    machine = create_machine(client, tokens, "M-LIST")
    agreement_id = open_agreement(client, tokens, machine["id"], [a, b]).json()["agreement"]["id"]
    listing = client.get("/shared-reserve-agreements",
                         headers=auth(tokens, "viewer"),
                         params={"stop_id": a}).json()["items"]
    assert len(listing) == 1
    assert listing[0]["id"] == agreement_id
    detail = client.get(f"/shared-reserve-agreements/{agreement_id}",
                        headers=auth(tokens, "viewer")).json()
    assert detail["agreement"]["backtest"]["backtest_days"] == [
        "2026-11-14", "2026-11-16", "2026-11-17",
    ]
