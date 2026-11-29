"""Shared reserve agreements: backtested reserves, dual signatures and queries."""
from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from domain import shared_reserves
from domain.contracts import SharedReserveRequest, Signature

router = APIRouter(tags=["Shared backup machine"])


@router.post("/shared-reserve-agreements", status_code=201)
def create_agreement(body: SharedReserveRequest, user=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return shared_reserves.create_agreement(conn, body, user["id"])


@router.get("/shared-reserve-agreements")
def list_agreements(stop_id: int | None = None, _=Depends(allow())):
    with transaction() as conn:
        return {"items": shared_reserves.list_agreements(conn, stop_id)}


@router.get("/shared-reserve-agreements/{agreement_id}")
def get_agreement(agreement_id: int, _=Depends(allow())):
    with transaction() as conn:
        return shared_reserves.agreement_detail(conn, agreement_id)


@router.post("/shared-reserve-agreements/{agreement_id}/signatures", status_code=200)
def sign(agreement_id: int, body: Signature, user=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return shared_reserves.sign(conn, agreement_id, body.stop_id, user["id"])
