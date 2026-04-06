"""Metrics endpoints (stub)."""

from fastapi import APIRouter

router = APIRouter()


@router.get("/nmae")
def nmae():
    """Compute NMAE of dayahead forecast vs actual. (Not yet implemented.)"""
    return {"status": "not_implemented"}
