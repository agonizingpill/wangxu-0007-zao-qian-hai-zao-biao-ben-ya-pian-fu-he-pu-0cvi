"""Mount independently operated archive routes."""
from fastapi import APIRouter

from domain import (attestations, benchmarks, exchange, inspections, intake, receipts,
                    sleeves, tickets)

router = APIRouter()
for module in (intake, sleeves, benchmarks, inspections, attestations, exchange, receipts, tickets):
    router.include_router(module.router)
