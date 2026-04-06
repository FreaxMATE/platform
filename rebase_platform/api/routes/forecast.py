"""Forecast read/write endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, Request

from rebase_platform.api.auth import get_current_org

router = APIRouter()


@router.get("/")
def read_forecast(
    request: Request,
    org: dict = Depends(get_current_org),
    site: Optional[str] = None,
    asset: Optional[str] = None,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
):
    """Read forecast data for the authenticated org's assets."""
    client = request.app.state.client
    result = client.read_forecast(
        org_id=org["org_id"],
        site=site,
        asset=asset,
        start=start,
        end=end,
    )
    if result is None:
        return {"data": [], "message": "No forecast series found"}
    # Return as JSON-serializable dict
    df = result.to_pandas()
    return {"data": df.reset_index().to_dict(orient="records")}


@router.post("/")
def write_forecast(
    request: Request,
    org: dict = Depends(get_current_org),
    site: str = "",
    asset: str = "",
    role: str = "forecast",
):
    """Write forecast data for an asset. Body should be time series data."""
    # TODO: Parse request body as DataFrame
    return {"status": "not_implemented", "message": "POST /forecast endpoint stub"}
