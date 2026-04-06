"""Structure management endpoints."""

from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Depends, Request

from rebase_platform.api.auth import get_current_org

router = APIRouter()


@router.get("/portfolios")
def list_portfolios(
    request: Request,
    org: dict = Depends(get_current_org),
):
    """List all portfolios for the authenticated org."""
    client = request.app.state.client
    return client.get_portfolios(org["org_id"])


@router.get("/assets")
def list_assets(
    request: Request,
    org: dict = Depends(get_current_org),
    site: str | None = None,
    asset_type: str | None = None,
):
    """List assets for the authenticated org."""
    client = request.app.state.client
    return client.get_assets(org["org_id"], asset_type=asset_type)


@router.post("/apply")
def apply_structure(
    request: Request,
    config: Dict[str, Any],
    org: dict = Depends(get_current_org),
):
    """Apply a declared org structure."""
    client = request.app.state.client
    plan = client.apply_org_structure(org["org_id"], config)
    return {"summary": plan.summary(), "actions": len(plan.actions)}


@router.post("/plan")
def plan_structure(
    request: Request,
    config: Dict[str, Any],
    org: dict = Depends(get_current_org),
):
    """Dry-run: preview changes without applying."""
    client = request.app.state.client
    plan = client.apply_org_structure(org["org_id"], config, dry_run=True)
    return {"summary": plan.summary(), "actions": len(plan.actions)}
