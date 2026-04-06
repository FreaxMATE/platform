"""FastAPI application for the Rebase Energy Platform."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI

from rebase_platform.client import PlatformClient
from rebase_platform.api.routes import forecast, structure

load_dotenv()


@asynccontextmanager
async def lifespan(app: FastAPI):
    pg_url = os.environ.get("PLATFORM_PG_DSN") or os.environ.get("DATABASE_URL")
    ch_url = os.environ.get("TIMEDB_CH_URL")
    if not pg_url:
        raise RuntimeError("PLATFORM_PG_DSN environment variable not set")
    if not ch_url:
        raise RuntimeError("TIMEDB_CH_URL environment variable not set")

    app.state.client = PlatformClient(pg_url=pg_url, ch_url=ch_url)
    yield
    app.state.client.close()


app = FastAPI(
    title="Rebase Energy Platform",
    version="0.1.0",
    lifespan=lifespan,
)

app.include_router(structure.router, prefix="/structure", tags=["structure"])
app.include_router(forecast.router, prefix="/forecast", tags=["forecast"])


@app.get("/health")
def health():
    return {"status": "ok"}


def run():
    """Entry point for ``platform-api`` console script."""
    import uvicorn

    uvicorn.run(
        "rebase_platform.api.main:app",
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8000")),
        reload=True,
    )
