"""Local flag playground: uv run --group examples python examples/flag_playground.py.

Uses the remote API with server-side SSE updates. Set REFLAG_SECRET_KEY and optionally
REFLAG_API_BASE_URL; SSE uses /sse/server on that same base URL.
Set REFLAG_PLAYGROUND_HOST=0.0.0.0 for LAN/Tailscale access. There is no authentication
or Host allowlist; use only a trusted LAN or VPN.
"""

import asyncio
import json
import logging
import os
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.staticfiles import StaticFiles

from reflag import AsyncClient

ASSETS = Path(__file__).with_name("playground")
# Inherit the server's handlers/level for both the script and Uvicorn CLI.
logger = logging.getLogger("uvicorn.error.playground")


class EvaluationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    flag_key: str = Field(min_length=1)
    context: dict[str, Any] = Field(default_factory=dict)
    default: Any = None
    refresh: bool = True
    telemetry: bool = True


def create_app() -> FastAPI:
    if not os.getenv("REFLAG_PLAYGROUND_HOST", "127.0.0.1").strip():
        raise ValueError("REFLAG_PLAYGROUND_HOST must not be empty")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        secret_key = os.getenv("REFLAG_SECRET_KEY")
        if not secret_key:
            raise ValueError("Set REFLAG_SECRET_KEY before starting the playground")
        if os.getenv("REFLAG_OFFLINE", "false").lower() not in {"false", "0", "off"}:
            raise ValueError("Unset REFLAG_OFFLINE; the playground only supports live requests")
        api_base_url = os.getenv("REFLAG_API_BASE_URL", "https://front.reflag.com").rstrip("/")
        app.state.last_fetch = None
        app.state.fetch_count = 0
        app.state.evaluation_lock = asyncio.Lock()
        app.state.delivery = {
            "bulk_requests": 0,
            "acknowledged_batches": 0,
            "warning_batches": 0,
            "events_attempted": 0,
        }
        app.state.last_delivery = None

        async def on_request(request: httpx.Request) -> None:
            if request.method == "GET" and request.url.path.endswith("/flags"):
                app.state.fetch_count += 1
                app.state.last_fetch = {
                    "status_code": None,
                    "conditional": "if-none-match" in request.headers,
                    "etag": None,
                }
                logger.info(
                    "Refreshing /flags (request=%d, conditional=%s, target_version=%s)",
                    app.state.fetch_count,
                    app.state.last_fetch["conditional"],
                    request.url.params.get("waitForVersion"),
                )
            elif request.method == "GET" and request.url.path.endswith("/sse/server"):
                logger.info("Connecting to Reflag SSE stream")
            elif request.method == "POST" and request.url.path.endswith("/bulk"):
                events = json.loads(request.content)
                app.state.delivery["bulk_requests"] += 1
                app.state.delivery["events_attempted"] += len(events)
                # Counts only: never reflect contexts, credentials or event payloads.
                app.state.last_delivery = {
                    "status_code": None,
                    "acknowledged": False,
                    "warning": False,
                    "validation_error_count": 0,
                    "event_count": len(events),
                    "event_types": dict(Counter(event["type"] for event in events)),
                }

        async def on_response(response: httpx.Response) -> None:
            request = response.request
            if request.method == "GET" and request.url.path.endswith("/flags"):
                app.state.last_fetch = {
                    "status_code": response.status_code,
                    "conditional": "if-none-match" in request.headers,
                    "etag": response.headers.get("etag"),
                }
                logger.info(
                    "Flag refresh received HTTP %d (conditional=%s)",
                    response.status_code,
                    app.state.last_fetch["conditional"],
                )
            elif request.method == "GET" and request.url.path.endswith("/sse/server"):
                logger.info("Reflag SSE connection received HTTP %d", response.status_code)
            elif request.method == "POST" and request.url.path.endswith("/bulk"):
                delivery = app.state.last_delivery
                delivery["status_code"] = response.status_code
                if not response.is_success:
                    return
                await response.aread()
                try:
                    data = response.json()
                except ValueError:
                    return
                if not isinstance(data, dict) or data.get("success") is not True:
                    return
                delivery["acknowledged"] = True
                app.state.delivery["acknowledged_batches"] += 1
                errors = data.get("validationErrors", [])
                delivery["validation_error_count"] = len(errors) if isinstance(errors, list) else 0
                delivery["warning"] = bool(data.get("warning") or data.get("error") or errors)
                if delivery["warning"]:
                    app.state.delivery["warning_batches"] += 1
                    logger.warning(
                        "Reflag bulk response reported warnings (%d validation errors)",
                        delivery["validation_error_count"],
                    )

        hooks: dict[str, list[Callable[..., Awaitable[None]]]] = {
            "request": [on_request],
            "response": [on_response],
        }
        # Keep the long-lived SSE stream in a separate pool from flags/telemetry.
        async with (
            httpx.AsyncClient(event_hooks=hooks) as http,
            httpx.AsyncClient(event_hooks=hooks) as sse_http,
        ):
            client = AsyncClient(
                http_client=http,
                sse_http_client=sse_http,
                secret_key=secret_key,
                api_base_url=api_base_url,
                push_url=f"{api_base_url}/sse/server",
                logger=logger,
                offline=False,
                sync_mode="push",
                min_refresh_interval=0,
                fetch_retries=0,
                fetch_timeout=5,
            )
            client.clear_flag_overrides()  # Test definitions, never environment overrides.
            async with client:
                app.state.reflag = client
                logger.info(
                    "SDK initialized (status=%s, accepted_version=%s, sync_mode=push/SSE)",
                    client.status,
                    client.flag_state_version,
                )
                yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    async def check_request(request: Request) -> Response | None:
        if request.method == "POST":
            origin = request.headers.get("origin")
            if origin is not None and origin != str(request.base_url).rstrip("/"):
                return JSONResponse({"detail": "Cross-origin requests are not permitted"}, 403)
            if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
                return JSONResponse({"detail": "Send application/json"}, 415)
            if len(await request.body()) > 65_536:
                return JSONResponse({"detail": "Request exceeds 64 KiB"}, 413)
        return None

    @app.middleware("http")
    async def request_guards(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await check_request(request)
        if response is None:
            response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        return response

    def status() -> dict[str, Any]:
        client = app.state.reflag
        return {
            "mode": "live",
            "client_status": client.status,
            "flag_state_version": client.flag_state_version,
            "flags": [flag["key"] for flag in client.get_flag_definitions()["flags"]],
            "fetch_count": app.state.fetch_count,
            "last_fetch": app.state.last_fetch,
            "telemetry": {**app.state.delivery, "last_delivery": app.state.last_delivery},
        }

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(ASSETS / "index.html")

    @app.get("/api/status")
    async def get_status() -> dict[str, Any]:
        return status()

    @app.post("/evaluate")
    async def evaluate(body: EvaluationRequest) -> dict[str, Any]:
        client = app.state.reflag
        # Serialize this smoke tool's evaluations/flushes to keep delivery deltas distinct.
        async with app.state.evaluation_lock:
            try:
                context = client.bind(body.context, telemetry=False).context
                if body.refresh:
                    await client.refresh_flags()
                    logger.info(
                        "Flag refresh finished (status=%s, accepted_version=%s)",
                        client.status,
                        client.flag_state_version,
                    )
                metadata = status()
                if client.status != "ready":
                    raise HTTPException(
                        503, "No valid definitions received; inspect the server logs"
                    )
                if body.flag_key not in metadata.pop("flags"):
                    raise HTTPException(404, "Flag key is not in the accepted definitions")
                before = app.state.delivery.copy()
                value = client.get_flag(
                    body.flag_key, context=context, default=body.default, telemetry=body.telemetry
                )
                if body.telemetry:
                    await client.flush()
            except (TypeError, ValueError):
                raise HTTPException(422, "Invalid context or default JSON value") from None
            delivery = {key: count - before[key] for key, count in app.state.delivery.items()}
            outcome = "disabled"
            if body.telemetry:
                if not delivery["bulk_requests"]:
                    outcome = "deduplicated_or_empty"
                elif delivery["acknowledged_batches"] != delivery["bulk_requests"]:
                    outcome = "failed"
                elif delivery["warning_batches"]:
                    outcome = "warning"
                else:
                    outcome = "acknowledged"
            metadata["telemetry"] = {
                "enabled": body.telemetry,
                "outcome": outcome,
                **delivery,
                "last_delivery": app.state.last_delivery if delivery["bulk_requests"] else None,
            }
            return {"flag_key": body.flag_key, "value": value, **metadata}

    app.mount("/static", StaticFiles(directory=ASSETS), name="static")
    return app


app = create_app()

if __name__ == "__main__":
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(name)s %(levelname)s %(message)s")
    uvicorn.run(
        app,
        host=os.getenv("REFLAG_PLAYGROUND_HOST", "127.0.0.1").strip(),
        port=8000,
        proxy_headers=False,
    )
