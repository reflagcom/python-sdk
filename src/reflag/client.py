"""Synchronous client. Create one per worker and close it at application shutdown."""

import socket
import sys
import threading
import time
from collections import deque
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any, Unpack
from weakref import WeakSet

import httpx
from httpx_sse import SSEError, connect_sse

from ._internal.config import Options
from ._internal.core import BoundReads, Core, Snapshot
from ._internal.transport import (
    SSE_READ_TIMEOUT,
    DeadlineStream,
    FetchError,
    decode,
    event_version,
    retry_delay,
)
from .fallback import FallbackProvider, _validate_provider
from .types import Context


class Client(Core):
    def __init__(
        self,
        *,
        http_client: httpx.Client | None = None,
        sse_http_client: httpx.Client | None = None,
        fallback_provider: FallbackProvider | None = None,
        **options: Unpack[Options],
    ) -> None:
        super().__init__(options)
        for transport in (http_client, sse_http_client):
            if transport is not None and not isinstance(transport, httpx.Client):
                raise TypeError("Client requires synchronous HTTPX clients")
        _validate_provider(fallback_provider, allow_async=False)
        if http_client is not None and sse_http_client is http_client:
            raise ValueError("sse_http_client must have a dedicated connection pool")
        self._http = http_client
        self._sse_http = sse_http_client
        self._owns_http = http_client is None
        self._owns_sse = sse_http_client is None
        self._provider = fallback_provider
        self._init_lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._refresh_cv = threading.Condition()
        self._refreshing = False
        self._active_target: int | None = None
        self._pending: Any = ...
        self._stop = threading.Event()
        self._events_ready = threading.Event()
        self._saves_ready = threading.Event()
        self._saves: deque[tuple[Snapshot, str | None]] = deque()
        self._workers: list[threading.Thread] = []
        self._close_deadline: float | None = None
        self._sse_response: httpx.Response | None = None
        # None stops new I/O once pool shutdown starts; weak refs release retired sockets.
        self._http_sockets: WeakSet[socket.socket] | None = WeakSet()
        self._http_calls = 0
        self._notify_events = self._events_ready.set

    def __enter__(self) -> "Client":
        try:
            self.initialize()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _start_worker(self, target: Any, name: str) -> None:
        with self._lock:
            if self._closed:
                return
            worker = threading.Thread(target=target, name=f"reflag-{name}", daemon=True)
            self._workers.append(worker)
            worker.start()

    def initialize(self) -> None:
        self._ensure_open()
        with self._init_lock:
            self._ensure_open()
            if self._initialized:
                return
            with self._lock:
                self._ensure_open()
                self._status = "starting"
                if self._config.offline:
                    self._status = "offline"
                elif self._http is None:
                    self._http = httpx.Client(timeout=self._config.fetch_timeout)
            if not self._config.offline:
                if self._provider:
                    self._start_worker(self._save_loop, "persistence")
                self._start_worker(self._batch_loop, "telemetry")
                if self._config.sync_mode == "push":
                    with self._lock:
                        self._ensure_open()
                        if self._sse_http is None:
                            self._sse_http = httpx.Client(timeout=self._config.fetch_timeout)
                    self._start_worker(self._push_loop, "push")
                self.refresh_flags()
                if self._config.sync_mode == "polling":
                    self._start_worker(self._poll_loop, "polling")
                with self._lock:
                    if not self._closed and self._snapshot is None:
                        self._status = "degraded"
            with self._lock:
                if not self._closed:
                    self._initialized = True

    def bind(
        self,
        context: Context,
        *,
        telemetry: bool = True,
        active: bool | None = None,
    ) -> "BoundClient":
        return BoundClient(self, context, telemetry, active)

    def update_user(
        self,
        user_id: str | int,
        *,
        attributes: Mapping[str, object] | None = None,
        active: bool | None = None,
    ) -> None:
        self._entity_event("user", user_id, attributes=attributes, active=active)

    def update_company(
        self,
        company_id: str | int,
        *,
        user_id: str | int | None = None,
        attributes: Mapping[str, object] | None = None,
        active: bool | None = None,
    ) -> None:
        self._entity_event(
            "company", company_id, user_id=user_id, attributes=attributes, active=active
        )

    def track(
        self,
        user_id: str | int,
        event: str,
        *,
        company_id: str | int | None = None,
        attributes: Mapping[str, object] | None = None,
        active: bool | None = None,
    ) -> None:
        self._track(user_id, event, company_id=company_id, attributes=attributes, active=active)

    def refresh_flags(self, wait_for_version: int | None = None) -> None:
        self._needs_target(wait_for_version)  # Validate before any I/O.
        if self.status == "new":
            self.initialize()
            if wait_for_version is None:
                return
        if not self._needs_target(wait_for_version) or self._config.offline:
            return
        with self._refresh_cv:
            if self._refreshing:
                if wait_for_version is not None and (
                    self._active_target is None or wait_for_version > self._active_target
                ):
                    self._pending = (
                        max(wait_for_version, self._pending)
                        if isinstance(self._pending, int)
                        else wait_for_version
                    )
                while self._refreshing and not self._closed:
                    self._refresh_cv.wait()
                return
            self._refreshing = True
            self._active_target = wait_for_version
            self._pending = wait_for_version
        released = False
        try:
            while not self._stop.is_set():
                with self._refresh_cv:
                    target = self._pending
                    self._pending = ...
                    self._active_target = target
                if self._needs_target(target):
                    self._refresh_one(target)
                with self._refresh_cv:
                    if self._pending is ...:
                        self._refreshing = False
                        released = True
                        self._refresh_cv.notify_all()
                        return
        finally:
            if not released:
                with self._refresh_cv:
                    self._refreshing = False
                    self._refresh_cv.notify_all()

    def _refresh_one(self, target: int | None) -> None:
        delay = self._refresh_delay(target)
        if self._stop.wait(delay):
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
                    self._http = httpx.Client(timeout=self._config.fetch_timeout)
                with self._http_io() as extensions:
                    response = self._http.get(
                        self._config.api_base_url + path,
                        headers=headers,
                        timeout=self._config.fetch_timeout,
                        follow_redirects=False,
                        extensions=extensions,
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
                        with self._lock:
                            # Bound pending storage work; retain the newest queued snapshot.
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
                if self._stop.wait(delay):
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
                    self._accept_fallback(self._provider.load(self._namespace))
                except Exception:
                    self._warn("fallback-load", "Unable to load a valid Reflag fallback snapshot")

    def _save_loop(self) -> None:
        while True:
            self._saves_ready.wait()
            self._saves_ready.clear()
            while True:
                with self._lock:
                    work = self._saves.popleft() if self._saves else None
                if work is None:
                    break
                snapshot, etag = work
                try:
                    assert self._provider is not None
                    self._provider.save(self._namespace, self._fallback_snapshot(snapshot))
                    self._publish_etag(snapshot, etag)
                except Exception:
                    self._warn("fallback-save", "Unable to save Reflag fallback snapshot")
            if self._stop.is_set():
                return

    def _flush(self) -> None:
        deadline = self._close_deadline
        acquired = self._flush_lock.acquire(
            timeout=-1 if deadline is None else max(0, deadline - time.monotonic())
        )
        if not acquired:
            return
        try:
            with self._lock:
                remaining = len(self._events)
            while remaining:
                if self._close_deadline is not None and time.monotonic() >= self._close_deadline:
                    return
                batch = self._take_batch(remaining)
                if not batch:
                    return
                remaining -= len(batch)
                if self._http is None:
                    self._http = httpx.Client(timeout=self._config.fetch_timeout)
                deadline = self._close_deadline
                timeout = self._config.fetch_timeout
                if deadline is not None:
                    timeout = min(timeout, deadline - time.monotonic())
                    if timeout <= 0:
                        return
                try:
                    with (
                        self._http_io() as extensions,
                        self._http.stream(
                            "POST",
                            self._config.api_base_url + "bulk",
                            json=batch,
                            headers=self._headers,
                            timeout=timeout,
                            follow_redirects=False,
                            extensions=extensions,
                        ) as response,
                    ):
                        assert isinstance(response.stream, httpx.SyncByteStream)
                        response.stream = DeadlineStream(
                            response.stream, lambda: self._close_deadline
                        )
                        response.read()
                        decode(response)
                except (httpx.HTTPError, FetchError):
                    self._warn(
                        "delivery", "Reflag telemetry delivery failed; batch was not retried"
                    )
        finally:
            self._flush_lock.release()
            # A pool constructed by in-flight I/O can appear after close() returns.
            if self._close_deadline is not None and time.monotonic() >= self._close_deadline:
                self._close_http()

    def flush(self) -> None:
        self._ensure_open()
        if not self._config.offline:
            self._flush()

    def _batch_loop(self) -> None:
        due = time.monotonic() + self._config.batch_interval
        while True:
            self._events_ready.wait(max(0, due - time.monotonic()))
            self._events_ready.clear()
            if self._stop.is_set():
                self._flush()
                return
            with self._lock:
                size = len(self._events)
            if size >= self._config.batch_size or time.monotonic() >= due:
                self._flush()
                due = time.monotonic() + self._config.batch_interval

    def _poll_loop(self) -> None:
        while not self._stop.wait(self._config.poll_interval):
            try:
                self.refresh_flags()
            except RuntimeError:
                return

    def _push_loop(self) -> None:
        assert self._sse_http is not None
        reconnect = False
        delay = 10.0
        try:
            while not self._stop.is_set():
                connected = False
                try:
                    with connect_sse(
                        self._sse_http,
                        "GET",
                        self._config.push_url,
                        headers=self._headers,
                        follow_redirects=False,
                        timeout=httpx.Timeout(self._config.fetch_timeout, read=SSE_READ_TIMEOUT),
                    ) as source:
                        self._sse_response = source.response
                        if self._stop.is_set():
                            return
                        source.response.raise_for_status()
                        # An event may still be processing when shutdown interrupts the socket.
                        # Do not begin another body read after that interruption.
                        assert isinstance(source.response.stream, httpx.SyncByteStream)
                        source.response.stream = DeadlineStream(
                            source.response.stream, lambda: 0.0 if self._stop.is_set() else None
                        )
                        connected = True
                        delay = 10
                        if reconnect:
                            self.refresh_flags()
                        for event in source.iter_sse():
                            if self._stop.is_set():
                                return
                            version = event_version(event)
                            if version is not None:
                                self.refresh_flags(version)
                except Exception as error:
                    if not self._stop.is_set():
                        if connected and not isinstance(error, SSEError):
                            self._logger.debug("Reflag push connection interrupted; reconnecting")
                        else:
                            self._warn("push", "Reflag push connection failed; reconnecting")
                finally:
                    self._sse_response = None
                reconnect = True
                if self._stop.wait(delay):
                    return
                delay = min(30, delay * 2)
        finally:
            if self._owns_sse:
                self._sse_http.close()

    def _http_accepts_io(self) -> bool:
        """Check the pool/deadline gate while holding _lock."""
        return self._http_sockets is not None and (
            self._close_deadline is None or time.monotonic() < self._close_deadline
        )

    @contextmanager
    def _http_io(self) -> Iterator[dict[str, Any] | None]:
        if not self._owns_http:
            yield None
            return
        with self._lock:
            allowed = self._http_accepts_io()
            if allowed:
                self._http_calls += 1
        if not allowed:
            self._close_http()
            raise httpx.ReadTimeout("Reflag shutdown deadline reached")
        try:
            yield {"trace": self._trace_http}
        finally:
            with self._lock:
                self._http_calls -= 1
                closing = self._http_calls == 0 and self._http_sockets is None
            if closing and self._http is not None:
                self._http.close()

    def _close_http(self) -> None:
        if not self._owns_http:
            return
        with self._lock:
            sockets = tuple(self._http_sockets or ())
            self._http_sockets = None
            active = self._http_calls
        for sock in sockets:
            self._shutdown_socket(sock)
        # Keep descriptors valid until readers wake; closing sooner can lose the wakeup.
        if not active and self._http is not None:
            self._http.close()

    @staticmethod
    def _shutdown_socket(sock: socket.socket) -> None:
        try:
            # SSLSocket.shutdown() clears SSL state before an in-flight reader can exit.
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        except OSError:
            pass

    def _trace_http(self, event: str, info: dict[str, Any]) -> None:
        # Capture before response headers, including new connections and TLS upgrades.
        if not self._owns_http or not event.endswith(
            (".connect_tcp.complete", ".start_tls.complete")
        ):
            return
        stream = info.get("return_value")
        sock = stream.get_extra_info("socket") if stream is not None else None
        if not isinstance(sock, socket.socket):
            return
        with self._lock:
            if self._http_accepts_io():
                assert self._http_sockets is not None
                self._http_sockets.add(sock)
                return
        # Interrupt connections arriving after pool shutdown starts or its deadline expires.
        self._shutdown_socket(sock)

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._ensure_open()
            deadline = time.monotonic() + self._config.shutdown_timeout
            with self._lock:
                self._close_deadline = deadline
                if not self._config.offline and not any(
                    worker.name == "reflag-telemetry" for worker in self._workers
                ):
                    self._start_worker(self._batch_loop, "telemetry")
                self._closed = True
                self._status = "closed"
                self._snapshot = None
            self._stop.set()
            self._events_ready.set()
            self._saves_ready.set()
            with self._refresh_cv:
                self._refresh_cv.notify_all()
            response = self._sse_response
            if response is not None:
                # Interrupt the dedicated SSE socket; the push worker's response
                # context handles final HTTP stream and pool disposal after reading exits.
                try:
                    stream = response.extensions.get("network_stream")
                    sock = stream.get_extra_info("socket") if stream is not None else None
                    if isinstance(sock, socket.socket):
                        self._shutdown_socket(sock)
                        if sys.platform == "win32":
                            # Winsock's timeout-mode wait may not wake on shutdown alone.
                            # Dispose the HTTP response/pool only after its reader exits.
                            sock.close()
                except OSError:
                    pass
            # The telemetry worker drains; never run blocking HTTP on the closing thread.
            for worker in self._workers:
                worker.join(max(0, deadline - time.monotonic()))
            # A push worker outliving the budget disposes its owned pool on exit.
            if (
                self._owns_sse
                and self._sse_http is not None
                and not any(
                    worker.name == "reflag-push" and worker.is_alive() for worker in self._workers
                )
            ):
                self._sse_http.close()
            self._close_http()


class BoundClient(BoundReads):
    def track(
        self,
        event: str,
        *,
        attributes: Mapping[str, object] | None = None,
        active: bool | None = None,
    ) -> None:
        self._track_bound(event, attributes=attributes, active=active)
