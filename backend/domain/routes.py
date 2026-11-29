"""Public API for tour laundry preparation."""
from fastapi import APIRouter

from domain import (
    backup_machine_routes,
    booking_routes,
    calendar_routes,
    forecast_routes,
    shared_reserve_routes,
)

router = APIRouter()
for service in (
    calendar_routes,
    forecast_routes,
    booking_routes,
    backup_machine_routes,
    shared_reserve_routes,
):
    router.include_router(service.router)
