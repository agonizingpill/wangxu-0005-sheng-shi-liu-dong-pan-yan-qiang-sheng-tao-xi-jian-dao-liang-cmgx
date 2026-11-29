"""Shared backup-machine reserves built from three common wash-day backtests.

Two tour stops washing on the same day may reserve one backup machine.  The
reserve size is recomputed with the original Holt model: for each of the three
most recent days on which both stops were open, both stops re-forecast that day
using only earlier ledger entries.  The largest positive gap between the two
stops' combined actual intake and combined forecast becomes the shared reserve.
"""
from datetime import timedelta
from math import ceil

from psycopg.types.json import Jsonb

from core.errors import DomainError
from domain import backup_machines
from domain.calendars import day, stop
from domain.demand_series import MIN_OPEN_DAYS
from domain.holt import workload

BACKTEST_DAYS = 3


def history_before(conn, stop_row, work_on):
    """Calendar slice strictly before work_on, mirroring demand_series.snapshot."""
    if not stop_row["starts_on"] <= work_on <= stop_row["ends_on"]:
        raise DomainError(409, "Backtest day falls outside the tour stop")
    rows = conn.execute(
        "SELECT * FROM wash_days WHERE stop_id=%s AND work_on<%s ORDER BY work_on",
        (stop_row["id"], work_on),
    ).fetchall()
    indexed = {row["work_on"]: row for row in rows}
    data = []
    for offset in range((work_on - stop_row["starts_on"]).days):
        current = stop_row["starts_on"] + timedelta(days=offset)
        observed = indexed.get(current)
        if observed is None:
            raise DomainError(409, f"Wash calendar is missing {current.isoformat()}")
        count = observed["received_sleeves"]
        if observed["is_open"] and count is None:
            raise DomainError(409, f"Open day {current.isoformat()} still needs its arrival count")
        data.append({"date": current.isoformat(), "open": observed["is_open"], "sleeves": count})
    if sum(row["open"] for row in data) < MIN_OPEN_DAYS:
        raise DomainError(409, f"At least {MIN_OPEN_DAYS} observed open days are needed to backtest")
    return data


def common_open_days(conn, first_id, second_id, target_on):
    """The three most recent days before target_on on which both stops were open."""
    return conn.execute(
        """
        SELECT a.work_on,
               a.received_sleeves AS actual_first,
               b.received_sleeves AS actual_second
        FROM wash_days a
        JOIN wash_days b ON a.work_on = b.work_on
        WHERE a.stop_id=%s AND b.stop_id=%s
          AND a.work_on < %s AND a.is_open AND b.is_open
        ORDER BY a.work_on DESC LIMIT %s
        """,
        (first_id, second_id, target_on, BACKTEST_DAYS),
    ).fetchall()


def build_backtest(conn, first_id, second_id, target_on):
    first_stop = stop(conn, first_id)
    second_stop = stop(conn, second_id)
    # Both stops must still be open and uncounted on the shared target day.
    for stop_id in (first_id, second_id):
        target_day = day(conn, stop_id, target_on)
        if not target_day["is_open"]:
            raise DomainError(409, "The shared target day must be an open laundry day for both stops")
        if target_day["received_sleeves"] is not None:
            raise DomainError(409, "This laundry day already has its actual count")

    common = common_open_days(conn, first_id, second_id, target_on)
    if len(common) < BACKTEST_DAYS:
        raise DomainError(409, "Three common open wash days are required; a missing day blocks signing")

    details = []
    for row in reversed(common):  # chronological order for the stored record
        work_on = row["work_on"]
        if row["actual_first"] is None or row["actual_second"] is None:
            raise DomainError(409, f"Common wash day {work_on.isoformat()} is missing an intake count")
        first_result = workload(history_before(conn, first_stop, work_on))
        second_result = workload(history_before(conn, second_stop, work_on))
        actual_total = row["actual_first"] + row["actual_second"]
        forecast_total = first_result["predicted_sleeves"] + second_result["predicted_sleeves"]
        details.append({
            "date": work_on.isoformat(),
            "actual_sleeves": {str(first_id): row["actual_first"], str(second_id): row["actual_second"]},
            "forecast_sleeves": {
                str(first_id): first_result["predicted_sleeves"],
                str(second_id): second_result["predicted_sleeves"],
            },
            "actual_total": actual_total,
            "forecast_total": round(forecast_total, 2),
            "positive_gap": round(max(0.0, actual_total - forecast_total), 2),
        })

    largest_gap = max(item["positive_gap"] for item in details)
    reserve = ceil(largest_gap)
    return {
        "algorithm": "Holt damped trend backtest on the three most recent common open days",
        "backtest_days": [item["date"] for item in details],
        "days": details,
        "reserve_sleeves": reserve,
    }


def agreement_detail(conn, agreement_id):
    agreement = conn.execute(
        "SELECT * FROM shared_reserve_agreements WHERE id=%s", (agreement_id,)
    ).fetchone()
    if agreement is None:
        raise DomainError(404, "Shared reserve agreement not found")
    parties = conn.execute(
        """
        SELECT p.stop_id, s.stop_code, p.signed_by, p.signed_at,
               (p.signed_at IS NOT NULL) AS is_signed
        FROM shared_reserve_parties p JOIN tour_stops s ON s.id=p.stop_id
        WHERE p.agreement_id=%s ORDER BY p.stop_id
        """,
        (agreement_id,),
    ).fetchall()
    usage_row = backup_machines.usage(conn, agreement["backup_machine_id"], agreement["target_on"])
    return {
        "agreement": agreement,
        "parties": parties,
        "machine_usage": usage_row,
    }


def create_agreement(conn, form, user_id):
    first_id, second_id = sorted(form.stop_ids)
    target_on = form.target_on
    selected_machine = backup_machines.machine(conn, form.backup_machine_id)
    backtest = build_backtest(conn, first_id, second_id, target_on)
    reserved_minutes = backup_machines.baskets_for_sleeves(
        selected_machine, backtest["reserve_sleeves"]
    )

    conflict = conn.execute(
        """
        SELECT 1 FROM shared_reserve_parties
        WHERE stop_id = ANY(%s) AND target_on=%s LIMIT 1
        """,
        (form.stop_ids, target_on),
    ).fetchone()
    if conflict is not None:
        raise DomainError(409, "Each stop may only hold one shared reserve per wash day")

    agreement = conn.execute(
        """
        INSERT INTO shared_reserve_agreements
            (backup_machine_id,target_on,stop_a_id,stop_b_id,reserve_sleeves,
             reserved_minutes,backtest,created_by)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
        RETURNING id
        """,
        (
            selected_machine["id"], target_on, first_id, second_id,
            backtest["reserve_sleeves"], reserved_minutes, Jsonb(backtest), user_id,
        ),
    ).fetchone()
    for stop_id in (first_id, second_id):
        conn.execute(
            "INSERT INTO shared_reserve_parties(agreement_id,stop_id,target_on) VALUES (%s,%s,%s)",
            (agreement["id"], stop_id, target_on),
        )
    return agreement_detail(conn, agreement["id"])


def sign(conn, agreement_id, stop_id, user_id):
    agreement = conn.execute(
        "SELECT * FROM shared_reserve_agreements WHERE id=%s FOR UPDATE", (agreement_id,)
    ).fetchone()
    if agreement is None:
        raise DomainError(404, "Shared reserve agreement not found")

    party = conn.execute(
        "SELECT * FROM shared_reserve_parties WHERE agreement_id=%s AND stop_id=%s FOR UPDATE",
        (agreement_id, stop_id),
    ).fetchone()
    if party is None:
        raise DomainError(404, "This stop is not a party to the shared reserve agreement")

    # Idempotent retry: never deduct shift minutes twice.
    if agreement["status"] == "signed":
        return agreement_detail(conn, agreement_id)
    if party["signed_at"] is None:
        conn.execute(
            "UPDATE shared_reserve_parties SET signed_by=%s, signed_at=now() WHERE agreement_id=%s AND stop_id=%s",
            (user_id, agreement_id, stop_id),
        )

    remaining = conn.execute(
        "SELECT count(*) AS open_count FROM shared_reserve_parties WHERE agreement_id=%s AND signed_at IS NULL",
        (agreement_id,),
    ).fetchone()["open_count"]
    if remaining:
        return agreement_detail(conn, agreement_id)

    # Both stops have now signed: serialise same-machine/same-day final signatures
    # through the machine row and its single usage row.
    selected_machine = backup_machines.machine(conn, agreement["backup_machine_id"], lock=True)
    usage_row = backup_machines.usage(conn, selected_machine["id"], agreement["target_on"], lock=True)
    used = usage_row["used_minutes"] if usage_row else 0
    if used + agreement["reserved_minutes"] > selected_machine["shift_minutes"]:
        # Rollback the whole signature: neither stop occupies any backup capacity.
        raise DomainError(409, "Backup machine shift cannot fit another whole-basket reservation")

    conn.execute(
        "UPDATE shared_reserve_agreements SET status='signed', signed_at=now() WHERE id=%s",
        (agreement_id,),
    )
    if agreement["reserved_minutes"]:
        conn.execute(
            """
            INSERT INTO backup_machine_shift_usage(backup_machine_id,target_on,used_minutes)
            VALUES (%s,%s,%s)
            ON CONFLICT (backup_machine_id,target_on)
            DO UPDATE SET used_minutes = backup_machine_shift_usage.used_minutes + EXCLUDED.used_minutes
            """,
            (selected_machine["id"], agreement["target_on"], agreement["reserved_minutes"]),
        )
    return agreement_detail(conn, agreement_id)


def list_agreements(conn, stop_id=None):
    if stop_id is None:
        return conn.execute(
            "SELECT * FROM shared_reserve_agreements ORDER BY target_on DESC, id DESC"
        ).fetchall()
    stop(conn, stop_id)
    return conn.execute(
        """
        SELECT a.* FROM shared_reserve_agreements a
        JOIN shared_reserve_parties p ON p.agreement_id=a.id
        WHERE p.stop_id=%s ORDER BY a.target_on DESC, a.id DESC
        """,
        (stop_id,),
    ).fetchall()


def signed_agreement(conn, stop_id, target_on):
    """The signed shared reserve covering this stop's target day, if any."""
    return conn.execute(
        """
        SELECT a.* FROM shared_reserve_agreements a
        JOIN shared_reserve_parties p ON p.agreement_id=a.id
        WHERE p.stop_id=%s AND a.target_on=%s AND a.status='signed'
        """,
        (stop_id, target_on),
    ).fetchone()
