"""Native asyncio lifecycle and I/O with synchronous, in-memory flag reads."""

import asyncio
import inspect
import time
from collections import deque
from collections.abc import Awaitable, Mapping
from typing import Any, Unpack, cast

import httpx
from httpx_sse import SSEError, aconnect_sse

from ._internal.config import Options
from ._internal.core import BoundReads, Core, Snapshot
from ._internal.transport import SSE_READ_TIMEOUT, FetchError, decode, event_version, retry_delay
from .fallback import AsyncFallbackProvider, FallbackProvider, _validate_provider
from .types import Context


class AsyncClient(Core):
    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        sse_http_client: httpx.AsyncClient | None = None,
        fallback_provider: FallbackProvider | AsyncFallbackProvider | None = None,
        **options: Unpack[Options],
    ) -> None:
        super().__init__(options)
        for transport in (http_client, sse_http_client):
            if transport is not None and not isinstance(transport, httpx.AsyncClient):
                raise TypeError("AsyncClient requires asynchronous HTTPX clients")
        _validate_provider(fallback_provider, allow_async=True)
        if http_client is not None and sse_http_client is http_client:
            raise ValueError("sse_http_client must have a dedicated connection pool")
        self._http = http_client
        self._sse_http = sse_http_client
        self._owns_http = http_client is None
        self._owns_sse = sse_http_client is None
        self._provider = fallback_provider
        self._loop: asyncio.AbstractEventLoop | None = None
        self._init_task: asyncio.Task[None] | None = None
        self._refresh_task: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._workers: list[asyncio.Task[None]] = []
        self._active_target: int | None = None
        self._pending: Any = ...
        self._stop = asyncio.Event()
        self._events_ready = asyncio.Event()
        self._saves_ready = asyncio.Event()
        self._flush_lock = asyncio.Lock()
        self._saves: deque[tuple[Snapshot, str | None]] = deque()

    def _ensure_loop(self) -> None:
        self._ensure_open()
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            raise RuntimeError("An AsyncClient must be used on its owning event loop")
        self._loop = loop

    async def __aenter__(self) -> "AsyncClient":
        try:
            await self.initialize()
        except BaseException:
            await self.aclose()
            raise
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def initialize(self) -> None:
        self._ensure_loop()
        if self._init_task is None:
            self._init_task = asyncio.create_task(self._initialize(), name="reflag-initialize")
        await asyncio.shield(self._init_task)

    def _start_worker(self, coroutine: Awaitable[None], name: str) -> None:
        self._workers.append(asyncio.ensure_future(coroutine))
        self._workers[-1].set_name(f"reflag-{name}")

    async def _initialize(self) -> None:
        self._status = "starting"
        if self._config.offline:
            self._status = "offline"
        else:
            if self._http is None:
                self._http = httpx.AsyncClient(timeout=self._config.fetch_timeout)
            assert self._loop is not None
            loop = self._loop

            def notify_events() -> None:
                loop.call_soon_threadsafe(self._events_ready.set)

            self._notify_events = notify_events
            if self._provider:
                self._start_worker(self._save_loop(), "persistence")
            self._start_worker(self._batch_loop(), "telemetry")
            if self._config.sync_mode == "push":
                if self._sse_http is None:
                    self._sse_http = httpx.AsyncClient(timeout=self._config.fetch_timeout)
                self._start_worker(self._push_loop(), "push")
            await self.refresh_flags()
            if self._config.sync_mode == "polling":
                self._start_worker(self._poll_loop(), "polling")
            if self._snapshot is None:
                self._status = "degraded"
        self._initialized = True

    def bind(
        self,
        context: Context,
        *,
        telemetry: bool = True,
        active: bool | None = None,
    ) -> "AsyncBoundClient":
        return AsyncBoundClient(self, context, telemetry, active)

    async def update_user(
        self,
        user_id: str | int,
        *,
        attributes: Mapping[str, object] | None = None,
        active: bool | None = None,
    ) -> None:
        self._ensure_loop()
        self._entity_event("user", user_id, attributes=attributes, active=active)

    async def update_company(
        self,
        company_id: str | int,
        *,
        user_id: str | int | None = None,
        attributes: Mapping[str, object] | None = None,
        active: bool | None = None,
    ) -> None:
        self._ensure_loop()
        self._entity_event(
            "company", company_id, user_id=user_id, attributes=attributes, active=active
        )

    async def track(
        self,
        user_id: str | int,
        event: str,
        *,
        company_id: str | int | None = None,
        attributes: Mapping[str, object] | None = None,
        active: bool | None = None,
    ) -> None:
        self._ensure_loop()
        self._track(user_id, event, company_id=company_id, attributes=attributes, active=active)

    async def refresh_flags(self, wait_for_version: int | None = None) -> None:
        self._ensure_loop()
        self._needs_target(wait_for_version)  # Validate before any I/O.
        if self.status == "new":
            await self.initialize()
            if wait_for_version is None:
                return
        if not self._needs_target(wait_for_version) or self._config.offline:
            return
        if self._refresh_task is not None and not self._refresh_task.done():
            if wait_for_version is not None and (
                self._active_target is None or wait_for_version > self._active_target
            ):
                self._pending = (
                    max(self._pending, wait_for_version)
                    if isinstance(self._pending, int)
                    else wait_for_version
                )
        else:
            self._active_target = wait_for_version
            self._pending = wait_for_version
            self._refresh_task = asyncio.create_task(self._drain_refresh(), name="reflag-refresh")
        await asyncio.shield(self._refresh_task)

    async def _drain_refresh(self) -> None:
        while self._pending is not ... and not self._stop.is_set():
            target = self._pending
            self._pending = ...
            self._active_target = target
            if self._needs_target(target):
                await self._refresh_one(target)

    async def _sleep(self, seconds: float) -> bool:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
            return True
        except TimeoutError:
            return self._stop.is_set()

    async def _provider_call(self, name: str, *args: object) -> Any:
        assert self._provider is not None
        method = getattr(self._provider, name)
        if inspect.iscoroutinefunction(method):
            return await method(*args)
        result = await asyncio.to_thread(method, *args)
        return await result if inspect.isawaitable(result) else result

    async def _refresh_one(self, target: int | None) -> None:
        delay = self._refresh_delay(target)
        if delay and await self._sleep(delay):
            return
        self._last_fetch_start = time.monotonic()
        etag = self._validator(target)
        headers = {**self._headers, **({"If-None-Match": etag} if etag else {})}
        path = "flags" + (f"?waitForVersion={target}" if target is not None else "")
        recovery = etag is None
        attempt = 0
        while not self._stop.is_set():
            try:
                if self._http is None:
                    self._http = httpx.AsyncClient(timeout=self._config.fetch_timeout)
                response = await self._http.get(
                    self._config.api_base_url + path,
                    headers=headers,
                    timeout=self._config.fetch_timeout,
                    follow_redirects=False,
                )
                if response.status_code == 304:
                    if etag:
                        self._revalidated(etag)
                        return
                    if recovery:
                        recovery = False
                        continue
                    raise FetchError(retryable=True)
                body = decode(response)
                snapshot = self._accept_live(body)
                if snapshot:
                    validator = response.headers.get("etag")
                    if self._provider:
                        self._saves.clear()
                        self._saves.append((snapshot, validator))
                        self._saves_ready.set()
                    else:
                        self._publish_etag(snapshot, validator)
                return
            except (httpx.HTTPError, FetchError) as error:
                retryable = not isinstance(error, FetchError) or error.retryable
                if not retryable or attempt >= self._config.fetch_retries:
                    break
                delay = retry_delay(attempt, error if isinstance(error, FetchError) else None)
                attempt += 1
                if await self._sleep(delay):
                    return
            except (ValueError, TypeError, RecursionError):
                break
        self._warn(
            "fetch-failed", "Unable to refresh Reflag definitions; retaining last known values"
        )
        if not self._fallback_attempted:
            self._fallback_attempted = True
            if self._provider:
                try:
                    self._accept_fallback(await self._provider_call("load", self._namespace))
                except Exception:
                    self._warn("fallback-load", "Unable to load a valid Reflag fallback snapshot")

    async def _save_loop(self) -> None:
        while True:
            await self._saves_ready.wait()
            self._saves_ready.clear()
            while self._saves:
                snapshot, etag = self._saves.popleft()
                try:
                    await self._provider_call(
                        "save", self._namespace, self._fallback_snapshot(snapshot)
                    )
                    self._publish_etag(snapshot, etag)
                except Exception:
                    self._warn("fallback-save", "Unable to save Reflag fallback snapshot")
            if self._stop.is_set():
                return

    async def _flush(self) -> None:
        async with self._flush_lock:
            with self._lock:
                remaining = len(self._events)
            while remaining:
                batch = self._take_batch(remaining)
                if not batch:
                    return
                remaining -= len(batch)
                if self._http is None:
                    self._http = httpx.AsyncClient(timeout=self._config.fetch_timeout)
                try:
                    response = await self._http.post(
                        self._config.api_base_url + "bulk",
                        json=batch,
                        headers=self._headers,
                        timeout=self._config.fetch_timeout,
                        follow_redirects=False,
                    )
                    decode(response)
                except (httpx.HTTPError, FetchError):
                    self._warn(
                        "delivery", "Reflag telemetry delivery failed; batch was not retried"
                    )

    async def flush(self) -> None:
        self._ensure_loop()
        if not self._config.offline:
            await self._flush()

    async def _batch_loop(self) -> None:
        due = time.monotonic() + self._config.batch_interval
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._events_ready.wait(), max(0, due - time.monotonic()))
            except TimeoutError:
                pass
            self._events_ready.clear()
            with self._lock:
                size = len(self._events)
            if size >= self._config.batch_size or time.monotonic() >= due:
                await self._flush()
                due = time.monotonic() + self._config.batch_interval

    async def _poll_loop(self) -> None:
        while not await self._sleep(self._config.poll_interval):
            await self.refresh_flags()

    async def _push_loop(self) -> None:
        assert self._sse_http is not None
        reconnect = False
        delay = 10.0
        while not self._stop.is_set():
            connected = False
            try:
                async with aconnect_sse(
                    self._sse_http,
                    "GET",
                    self._config.push_url,
                    headers=self._headers,
                    follow_redirects=False,
                    timeout=httpx.Timeout(self._config.fetch_timeout, read=SSE_READ_TIMEOUT),
                ) as source:
                    source.response.raise_for_status()
                    connected = True
                    delay = 10
                    if reconnect:
                        await self.refresh_flags()
                    async for event in source.aiter_sse():
                        version = event_version(event)
                        if version is not None:
                            await self.refresh_flags(version)
            except Exception as error:
                if not self._stop.is_set():
                    if connected and not isinstance(error, SSEError):
                        self._logger.debug("Reflag push connection interrupted; reconnecting")
                    else:
                        self._warn("push", "Reflag push connection failed; reconnecting")
            reconnect = True
            if await self._sleep(delay):
                return
            delay = min(30, delay * 2)

    async def aclose(self) -> None:
        if self._close_task is None:
            self._ensure_loop()
            with self._lock:
                self._closed = True
                self._status = "closed"
                self._snapshot = None
            self._notify_events = lambda: None
            self._close_task = asyncio.create_task(self._close(), name="reflag-close")
        await asyncio.shield(self._close_task)

    async def _close(self) -> None:
        self._stop.set()
        self._events_ready.set()
        self._saves_ready.set()
        foreground = [
            task
            for task in (self._init_task, self._refresh_task)
            if task is not None and not task.done()
        ]
        for task in foreground:
            task.cancel()
        await asyncio.gather(*foreground, return_exceptions=True)
        try:
            async with asyncio.timeout(self._config.shutdown_timeout):
                if not self._config.offline:
                    await self._flush()
                # Give already accepted fallback writes a chance to finish before cancellation.
                for task in self._workers:
                    if task.get_name() == "reflag-persistence":
                        await asyncio.shield(task)
        except TimeoutError:
            self._warn("shutdown", "Reflag shutdown drain exceeded its time budget")
        finally:
            for task in self._workers:
                task.cancel()
            await asyncio.gather(*self._workers, return_exceptions=True)
            if self._owns_sse and self._sse_http is not None:
                await self._sse_http.aclose()
            if self._owns_http and self._http is not None:
                await self._http.aclose()


class AsyncBoundClient(BoundReads):
    async def track(
        self,
        event: str,
        *,
        attributes: Mapping[str, object] | None = None,
        active: bool | None = None,
    ) -> None:
        cast(AsyncClient, self._root)._ensure_loop()
        self._track_bound(event, attributes=attributes, active=active)
