"""API key authentication dependency for FastAPI."""

from __future__ import annotations

from typing import Any, Dict

from fastapi import Header, HTTPException, Request


async def get_current_org(
    request: Request,
    authorization: str = Header(..., description="API key"),
) -> Dict[str, Any]:
    """FastAPI dependency that validates the API key and returns org context.

    Usage::

        @router.get("/portfolios")
        def list_portfolios(org: dict = Depends(get_current_org)):
            ...
    """
    client = request.app.state.client
    org_info = client.authenticate(authorization)
    if org_info is None:
        raise HTTPException(status_code=401, detail="Invalid or expired API key")
    return org_info
