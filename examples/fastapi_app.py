"""Optional example: uv run --with fastapi --with uvicorn uvicorn examples.fastapi_app:app.

Set REFLAG_SECRET_KEY, or REFLAG_OFFLINE=true. No framework dependency is required
by the reflag package. Construct the client in lifespan, after worker fork.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import cast

from fastapi import FastAPI, Request

from reflag import AsyncClient


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    async with AsyncClient() as client:
        app.state.reflag = client
        yield


app = FastAPI(lifespan=lifespan)


@app.get("/dashboard/{user_id}")
async def dashboard(user_id: str, request: Request) -> dict[str, object]:
    client = cast(AsyncClient, request.app.state.reflag)
    bound = client.bind({"user": {"id": user_id}})
    enabled = bound.get_flag("new-dashboard")  # Local read; deliberately no await.
    if enabled:
        await bound.track("dashboard-opened")
    return {"enabled": enabled, "model": bound.get_flag("model-config", default={"name": "small"})}
