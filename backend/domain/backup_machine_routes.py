"""Backup machine registry and per-day occupied shift minutes."""
from datetime import date

from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from domain import backup_machines
from domain.contracts import BackupMachine

router = APIRouter(tags=["Shared backup machine"])


@router.post("/backup-machines", status_code=201)
def add_machine(body: BackupMachine, _=Depends(allow("admin"))):
    with transaction() as conn:
        return backup_machines.add_machine(conn, body)


@router.get("/backup-machines")
def list_machines(_=Depends(allow())):
    with transaction() as conn:
        return {"items": backup_machines.list_machines(conn)}


@router.get("/backup-machines/{machine_id}/shift-usage")
def shift_usage(machine_id: int, target_on: date | None = None, _=Depends(allow())):
    with transaction() as conn:
        if target_on is None:
            return {"items": backup_machines.list_usage(conn, machine_id)}
        selected = backup_machines.machine(conn, machine_id)
        row = backup_machines.usage(conn, machine_id, target_on)
        return row or {
            "backup_machine_id": machine_id,
            "target_on": target_on,
            "used_minutes": 0,
            "available_minutes": selected["shift_minutes"],
        }
