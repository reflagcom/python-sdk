import asyncio
import faulthandler
import json
import logging
import socket
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest
from conftest import call, close
from test_revalidation import until

from reflag import AsyncClient, Client


@contextmanager
def server(collection):
    state = {
        "version": 1,
        "validators": [],
        "posts": [],
        "post_clients": [],
        "post_mode": "normal",
        "post_started": threading.Event(),
        "post_release": threading.Event(),
        "connected": threading.Event(),
        "notify": threading.Event(),
        "disconnect": threading.Event(),
        "connections": 0,
        "heartbeat_interval": None,
        "heartbeats": 0,
        "stop": threading.Event(),
    }

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/sse/server":
                state["connections"] += 1
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                state["connected"].set()
                heartbeat_at = time.monotonic()
                while not state["stop"].is_set():
                    if state["disconnect"].is_set():
                        state["disconnect"].clear()
                        self.close_connection = True
                        return
                    interval = state["heartbeat_interval"]
                    if interval is not None and time.monotonic() - heartbeat_at >= interval:
                        try:
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError):
                            return
                        heartbeat_at = time.monotonic()
                        state["heartbeats"] += 1
                    if state["notify"].wait(0.02):
                        state["notify"].clear()
                        message = (
                            b'data: {"name":"flags-updated",\r\n'
                            b'data: "data":"{\\"flagStateVersion\\":\\"2\\"}"}\r\n\r\n'
                        )
                        try:
                            for chunk in (message[:20], message[20:39], message[39:]):
                                self.wfile.write(chunk)
                                self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError):
                            return
                return
            state["validators"].append(self.headers.get("If-None-Match"))
            validator = f'W/"{state["version"]}"'
            if self.headers.get("If-None-Match") == validator:
                self.send_response(304)
                self.send_header("ETag", validator)
                self.end_headers()
                return
            body = json.dumps(
                {
                    "success": True,
                    "protocolVersion": 2,
                    "flagStateVersion": state["version"],
                    **collection,
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("ETag", validator)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            state["post_clients"].append(self.client_address)
            state["posts"].extend(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            state["post_started"].set()
            body = b'{"success":true}'
            if state["post_mode"] == "normal":
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if state["post_mode"] == "headers":
                wire = b"HTTP/1.1 200 OK\r\nContent-Length: 16\r\n\r\n" + body
            else:
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                wire = body
            try:
                for byte in wire:
                    if state["post_release"].is_set() or state["stop"].is_set():
                        return
                    self.wfile.write(bytes([byte]))
                    self.wfile.flush()
                    time.sleep(0.03)
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                self.close_connection = True

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=http.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{http.server_port}", state
    finally:
        state["stop"].set()
        http.shutdown()
        http.server_close()
        worker.join(1)


def test_sync_flush_preserves_http_keepalive(collection):
    with server(collection) as (url, state):
        with Client(
            secret_key="synthetic-test-key",
            api_base_url=url,
            sync_mode="polling",
            poll_interval=3600,
            batch_interval=3600,
        ) as client:
            client.track("synthetic-user", "first")
            client.flush()
            client.track("synthetic-user", "second")
            client.flush()
        assert [event["event"] for event in state["posts"]] == ["first", "second"]
        assert len(state["post_clients"]) == 2
        assert state["post_clients"][0] == state["post_clients"][1]


@pytest.mark.parametrize("owned", [False, True])
@pytest.mark.parametrize(("initialized", "inflight"), [(True, False), (True, True), (False, True)])
@pytest.mark.parametrize("mode", ["body", "headers"])
async def test_sync_shutdown_has_wall_clock_budget(collection, owned, initialized, inflight, mode):
    with server(collection) as (url, state), httpx.Client(trust_env=False) as http:
        options = {} if owned else {"http_client": http}
        client = Client(
            secret_key="synthetic-test-key",
            api_base_url=url,
            sync_mode="polling",
            poll_interval=3600,
            batch_interval=3600,
            shutdown_timeout=0.12,
            **options,
        )
        if initialized:
            client.initialize()
        client.track("synthetic-user", "event")
        state["post_mode"] = mode
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(client.flush) if inflight else None
            try:
                if inflight:
                    assert state["post_started"].wait(2)
                started = time.monotonic()
                client.close()
                assert time.monotonic() - started < 0.3
                assert client.status == "closed"
                assert not http.is_closed  # Never close a caller-owned application pool.
            finally:
                # Release header I/O before joining; caller-provided I/O can finish later.
                state["post_release"].set()
                client.close()
                if pending is not None:
                    try:
                        pending.result(2)
                    except TimeoutError:
                        faulthandler.dump_traceback()
                        raise
                await until(lambda: all(not worker.is_alive() for worker in client._workers))
                if owned:
                    assert client._http.is_closed


async def test_sync_shutdown_defers_owned_pool_close_until_inflight_io_exits(monkeypatch):
    started, release = threading.Event(), threading.Event()

    def handler(request):
        started.set()
        assert release.wait(3)
        return httpx.Response(200, json={"success": True})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = Client(secret_key="synthetic-test-key", shutdown_timeout=0.05)
        client.track("synthetic-user", "event")
        monkeypatch.setattr("reflag.client.httpx.Client", lambda **kwargs: http)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(client.flush)
            try:
                assert started.wait(2)
                before = time.monotonic()
                client.close()
                assert time.monotonic() - before < 0.3
                assert client.status == "closed"
                assert not http.is_closed, "Owned pool closed while a request was still using it"
            finally:
                release.set()
                pending.result(2)
                client.close()
        assert http.is_closed
        await until(lambda: all(not worker.is_alive() for worker in client._workers))


@pytest.mark.parametrize("owned", [False, True])
def test_sync_http_scope_sets_tracing_only_for_owned_pools(owned):
    with httpx.Client(trust_env=False) as http:
        client = Client(offline=True, http_client=http)
        client._owns_http = owned
        try:
            with client._http_io() as extensions:
                assert extensions == ({"trace": client._trace_http} if owned else None)
                assert client._http_calls == int(owned)
            assert client._http_calls == 0
        finally:
            client.close()
        assert http.is_closed is owned


def test_sync_shutdown_keeps_tls_state_until_a_paused_reader_exits(monkeypatch):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    started, release = threading.Event(), threading.Event()
    original_read = ssl.SSLSocket.read

    def paused_read(sock, *args, **kwargs):
        started.set()
        assert release.wait(3)
        return original_read(sock, *args, **kwargs)

    # No certificate or network service is needed to exercise the SSL read-state race.
    local, peer = socket.socketpair()
    with (
        peer,
        context.wrap_socket(
            local, server_hostname="sdk.test", do_handshake_on_connect=False
        ) as tls,
    ):
        monkeypatch.setattr(ssl.SSLSocket, "read", paused_read)

        def receive():
            try:
                return tls.recv(1)
            except OSError:
                return b""  # HTTPX maps transport errors, but not invalid SSL-state ValueErrors.

        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(receive)
            try:
                assert started.wait(2)
                Client._shutdown_socket(tls)
            finally:
                release.set()
            assert pending.result(2) == b""


def test_sync_shutdown_waits_for_last_owned_io_before_closing_pool():
    with httpx.Client(trust_env=False) as http:
        client = Client(offline=True, http_client=http)
        client._owns_http = True
        with client._http_io():
            with client._http_io():
                client.close()
                assert not http.is_closed
                with pytest.raises(httpx.ReadTimeout):
                    with client._http_io():
                        pytest.fail("Closed clients must not start more I/O")
                assert not http.is_closed
            assert not http.is_closed
        assert http.is_closed


@pytest.mark.parametrize("owned", [False, True])
@pytest.mark.parametrize("phase", ["open", "draining", "expired", "closed"])
@pytest.mark.parametrize(
    "event",
    [
        "connection.connect_tcp.complete",
        "connection.start_tls.complete",
        "http_proxy.start_tls.complete",
    ],
)
def test_sync_http_trace_respects_socket_ownership_and_deadline(owned, phase, event):
    local, peer = socket.socketpair()
    with local, peer:
        peer.settimeout(0.2)
        client = Client(offline=True)
        client._owns_http = owned
        if phase == "closed":
            client.close()  # Pool closed before the shutdown deadline elapsed.
        elif phase in ("draining", "expired"):
            client._close_deadline = time.monotonic() + (10 if phase == "draining" else -1)
        stream = SimpleNamespace(get_extra_info=lambda name: local if name == "socket" else None)
        try:
            client._trace_http(event, {"return_value": stream})
            tracked = bool(client._http_sockets and local in client._http_sockets)
            assert tracked == (owned and phase in ("open", "draining"))
            client.close()
            if owned:
                assert peer.recv(1) == b""  # Includes sockets arriving after close's deadline.
            else:
                local.sendall(b"x")  # Caller-owned sockets are neither tracked nor interrupted.
                assert peer.recv(1) == b"x"
        finally:
            client.close()


def test_sync_shutdown_interrupts_owned_sockets_before_closing_pool(monkeypatch):
    local, peer = socket.socketpair()
    with local, peer, httpx.Client(trust_env=False) as http:
        peer.settimeout(0.2)
        client = Client(offline=True, http_client=http)
        client._owns_http = True
        stream = SimpleNamespace(get_extra_info=lambda name: local if name == "socket" else None)
        client._trace_http("connection.connect_tcp.complete", {"return_value": stream})
        close_pool = http.close

        def close_after_shutdown():
            assert peer.recv(1) == b""
            close_pool()

        monkeypatch.setattr(http, "close", close_after_shutdown)
        client.close()
        assert http.is_closed
        assert not client._http_sockets


@pytest.mark.parametrize("cls", [Client, AsyncClient])
async def test_real_http_conditional_get(cls, collection):
    with server(collection) as (url, state):
        client = cls(
            secret_key="synthetic-test-key",
            api_base_url=url,
            sync_mode="polling",
            poll_interval=3600,
            min_refresh_interval=0,
        )
        try:
            await call(client, "initialize")
            snapshot = client._snapshot
            await call(client, "refresh_flags")
            assert client._snapshot is snapshot
            state["version"] = 2
            await call(client, "refresh_flags")
            assert client.flag_state_version == 2
            assert state["validators"] == [None, 'W/"1"', 'W/"1"']
        finally:
            await close(client)


@pytest.mark.parametrize("cls", [Client, AsyncClient])
async def test_reconnect_refresh_recovers_missed_update(cls, collection, monkeypatch):
    with server(collection) as (url, state):
        client = cls(
            secret_key="synthetic-test-key",
            api_base_url=url,
            push_url=url + "/sse/server",
            poll_interval=3600,
            min_refresh_interval=0,
        )
        # Accelerate reconnect backoff only; the 3600s poller must not recover this update.
        if isinstance(client, Client):
            original_wait = client._stop.wait
            monkeypatch.setattr(
                client._stop, "wait", lambda delay: original_wait(0.01 if delay <= 30 else delay)
            )
        else:
            original_sleep = client._sleep

            async def sleep(delay):
                return await original_sleep(0.01 if delay <= 30 else delay)

            monkeypatch.setattr(client, "_sleep", sleep)
        try:
            await call(client, "initialize")
            await until(state["connected"].is_set)
            state["version"] = 2
            state["disconnect"].set()  # No flags-updated event was delivered.
            await until(lambda: client.flag_state_version == 2)
            assert state["connections"] >= 2
            assert state["validators"] == [None, 'W/"1"']
        finally:
            state["stop"].set()
            await close(client)


@pytest.mark.parametrize("cls", [Client, AsyncClient])
async def test_push_heartbeats_do_not_race_idle_read_timeout(cls, collection, caplog):
    caplog.set_level(logging.INFO, logger="reflag")
    timeouts = []

    def scale_timeout(request):
        timeouts.append(dict(request.extensions["timeout"]))
        request.extensions["timeout"]["read"] *= 0.02

    async def async_scale_timeout(request):
        scale_timeout(request)

    http_cls = httpx.Client if cls is Client else httpx.AsyncClient
    hook = scale_timeout if cls is Client else async_scale_timeout
    sse_http = http_cls(event_hooks={"request": [hook]})
    with server(collection) as (url, state):
        # Scale real socket timeouts and heartbeats together. A delayed 40s heartbeat
        # exceeds the former 30s read timeout but fits within the new 90s budget.
        state["heartbeat_interval"] = 40 * 0.02
        client = cls(
            secret_key="synthetic-test-key",
            api_base_url=url,
            push_url=url + "/sse/server",
            sse_http_client=sse_http,
            fetch_timeout=1,
            batch_interval=3600,
            min_refresh_interval=0,
            shutdown_timeout=0.5,
        )
        try:
            await call(client, "initialize")
            await until(state["connected"].is_set)
            snapshot = client._snapshot
            await until(lambda: state["heartbeats"] >= 2)
            assert timeouts == [{"connect": 1, "read": 90, "write": 1, "pool": 1}]
            assert client._snapshot is snapshot
            assert state["connections"] == 1
            state["version"] = 2
            collection["flags"][0]["variants"]["on"] = False
            state["notify"].set()
            await until(lambda: client.flag_state_version == 2)
            assert client.get_flag("flag", telemetry=False) is False
            assert state["validators"] == [None, None]
            assert not [record for record in caplog.records if record.name == "reflag"]
            started = time.monotonic()
            await close(client)
            assert time.monotonic() - started < 1
            assert not sse_http.is_closed
            if isinstance(client, Client):
                assert all(not worker.is_alive() for worker in client._workers)
            else:
                assert all(worker.done() for worker in client._workers)
        finally:
            state["stop"].set()
            await close(client)
            await call(sse_http, "close" if cls is Client else "aclose")


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_sync_push_interrupts_the_socket_without_disposing_the_response(platform, monkeypatch):
    monkeypatch.setattr("reflag.client.sys", SimpleNamespace(platform=platform))
    local, peer = socket.socketpair()
    with local, peer:
        peer.settimeout(0.2)
        stream = SimpleNamespace(get_extra_info=lambda name: local if name == "socket" else None)
        response = httpx.Response(
            200, extensions={"network_stream": stream}, stream=httpx.ByteStream(b"")
        )
        with Client(offline=True) as client:
            client._sse_response = response
            client.close()
            assert peer.recv(1) == b""
            assert (local.fileno() == -1) is (platform == "win32")
            assert not response.is_closed
        response.close()


@pytest.mark.parametrize("owned", [False, True])
@pytest.mark.parametrize("phase", ["read", "event"])
def test_sync_push_shutdown_defers_stream_and_owned_pool_close(owned, phase, monkeypatch):
    started = threading.Event()
    release = threading.Event()
    closed_by = []
    reads_after_stop = []

    class Stream(httpx.SyncByteStream):
        def __iter__(self):
            if phase == "event":
                yield b'data: {"name":"flags-updated","data":{"flagStateVersion":2}}\n\n'
                reads_after_stop.append(client._stop.is_set())
            else:
                yield b": ping\n\n"
                started.set()
                assert release.wait(3)

        def close(self):
            closed_by.append(threading.current_thread().name)

    stream = Stream()
    http = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, headers={"Content-Type": "text/event-stream"}, stream=stream
            )
        )
    )
    client = Client(
        offline=True,
        sse_http_client=None if owned else http,
        shutdown_timeout=0.05,
    )
    if owned:
        client._sse_http = http
    if phase == "event":

        def refresh(version):
            assert version == 2
            started.set()
            assert release.wait(3)

        monkeypatch.setattr(client, "refresh_flags", refresh)
    try:
        client._start_worker(client._push_loop, "push")
        assert started.wait(2)
        before = time.monotonic()
        client.close()
        assert time.monotonic() - before < 0.3
        assert client.status == "closed"
        assert not closed_by, "Stream closed while its reader was still active"
        assert not http.is_closed
        assert client._workers[0].is_alive()
    finally:
        release.set()
        for worker in client._workers:
            worker.join(2)
        client.close()
        try:
            assert all(not worker.is_alive() for worker in client._workers)
            assert closed_by == ["reflag-push"]
            assert not reads_after_stop
            assert http.is_closed is owned
        finally:
            http.close()


@pytest.mark.parametrize("cls", [Client, AsyncClient])
async def test_push_and_stalled_stream_shutdown(cls, collection):
    with server(collection) as (url, state):
        client = cls(
            secret_key="synthetic-test-key",
            api_base_url=url,
            push_url=url + "/sse/server",
            min_refresh_interval=0,
            shutdown_timeout=0.5,
        )
        try:
            await call(client, "initialize")
            await until(state["connected"].is_set)
            state["version"] = 2
            state["notify"].set()
            await until(lambda: client.flag_state_version == 2)
            assert state["validators"] == [None, None]
            started = time.monotonic()
            await close(client)
            assert time.monotonic() - started < 1
            if isinstance(client, Client):
                if any(worker.is_alive() for worker in client._workers):
                    faulthandler.dump_traceback()
                assert all(not worker.is_alive() for worker in client._workers)
            else:
                assert all(worker.done() for worker in client._workers)
        finally:
            state["stop"].set()
            await close(client)
            await asyncio.sleep(0)
