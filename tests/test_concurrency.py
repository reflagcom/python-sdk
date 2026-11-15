import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from conftest import call, close, response
from test_revalidation import until

from reflag import AsyncClient, Client


def wire(collection, version):
    body = response(collection, version=version).json()
    flag = body["flags"][0]
    flag["sourceVersionId"] = f"source-{version}"
    flag["variants"] = {f"v{version}": True}
    flag["rules"][0]["result"]["variantKey"] = f"v{version}"
    return body


async def test_reads_hold_one_snapshot_for_values_and_metadata(factory, collection):
    client, _ = factory(max_pending_events=50_000, max_dedupe_entries=50_000)
    client._accept_live(wire(collection, 0))
    barrier = threading.Barrier(3)

    def writer():
        barrier.wait()
        for version in range(1, 101):
            client._accept_live(wire(collection, version))

    def reader():
        barrier.wait()
        for _ in range(250):
            assert client.get_flag("flag") is True

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(writer), pool.submit(reader), pool.submit(reader)]
        for future in futures:
            future.result(5)
    assert client._events
    for event in client._events:
        version = event["flagStateVersion"]
        assert event["evalResult"] == f"v{version}"
        assert event["sourceVersionId"] == f"source-{version}"


async def test_sync_refresh_coalesces_highest_target_and_preserves_pending_version(
    factory, runtime, collection
):
    if runtime != "sync":
        pytest.skip("synchronous coordination path")
    client, harness = factory()
    await call(client, "initialize")
    started, release = threading.Event(), threading.Event()
    warm = True

    def handler(request):
        nonlocal warm
        if warm:
            warm = False
            started.set()
            assert release.wait(3)
            return httpx.Response(304)
        assert request.url.params["waitForVersion"] == "5"
        return response(collection, version=5, etag='"v5"')

    harness.handler = handler
    with ThreadPoolExecutor(max_workers=4) as pool:
        first = pool.submit(client.refresh_flags)
        assert started.wait(3)
        plain = pool.submit(client.refresh_flags)
        lower = pool.submit(client.refresh_flags, 2)
        higher = pool.submit(client.refresh_flags, 5)
        try:
            await until(lambda: client._pending == 5)
        finally:
            release.set()
        for future in (first, plain, lower, higher):
            future.result(3)
    assert client.flag_state_version == 5
    assert len(harness.gets) == 3
    assert "if-none-match" not in harness.gets[-1].headers


async def test_sync_new_refresh_resets_the_active_target_before_coalescing(
    factory, runtime, collection
):
    if runtime != "sync":
        pytest.skip("synchronous refresh coordination")
    client, harness = factory()
    client.initialize()
    harness.default = httpx.Response(503)
    client.refresh_flags(5)
    started, release = threading.Event(), threading.Event()

    class PausingCondition(threading.Condition):
        armed = True

        def __exit__(self, *args):
            pause = self.armed and client._refreshing
            self.armed = False
            super().__exit__(*args)
            if pause:
                started.set()
                assert release.wait(3)

    client._refresh_cv = PausingCondition()

    def handler(request):
        if request.url.params.get("waitForVersion") == "2":
            return response(collection, version=2)
        return httpx.Response(304)

    harness.handler = handler
    with ThreadPoolExecutor(max_workers=2) as pool:
        ordinary = pool.submit(client.refresh_flags)
        assert started.wait(2)
        targeted = pool.submit(client.refresh_flags, 2)
        try:
            await until(lambda: client._pending == 2)
        finally:
            release.set()
        ordinary.result(2)
        targeted.result(2)
    assert client.flag_state_version == 2
    assert "if-none-match" not in harness.gets[-1].headers


async def test_async_cancelled_waiter_does_not_cancel_shared_refresh(factory, runtime, collection):
    if runtime != "async":
        pytest.skip("async coordination path")
    client, harness = factory()
    await client.initialize()
    started, release = asyncio.Event(), asyncio.Event()
    warm = True

    async def handler(request):
        nonlocal warm
        if warm:
            warm = False
            started.set()
            await release.wait()
            return httpx.Response(304)
        assert request.url.params["waitForVersion"] == "5"
        return response(collection, version=5)

    harness.handler = handler
    first = asyncio.create_task(client.refresh_flags())
    await started.wait()
    lower = asyncio.create_task(client.refresh_flags(2))
    higher = asyncio.create_task(client.refresh_flags(5))
    plain = asyncio.create_task(client.refresh_flags())
    await until(lambda: client._pending == 5)
    lower.cancel()
    with pytest.raises(asyncio.CancelledError):
        await lower
    release.set()
    await asyncio.gather(first, higher, plain)
    assert client.flag_state_version == 5
    assert len(harness.gets) == 3
    assert "if-none-match" not in harness.gets[-1].headers


@pytest.mark.parametrize("owned", [False, True])
def test_failed_sync_context_entry_closes_workers_and_owned_transport(monkeypatch, owned):
    def handler(request):
        raise RuntimeError("synthetic initialization failure")

    http = httpx.Client(transport=httpx.MockTransport(handler))
    options = {} if owned else {"http_client": http}
    if owned:
        monkeypatch.setattr("reflag.client.httpx.Client", lambda **kwargs: http)
    client = Client(secret_key="synthetic-test-key", sync_mode="polling", **options)
    try:
        with pytest.raises(RuntimeError, match="synthetic initialization failure"):
            with client:
                pytest.fail("Failed context entry must not enter the body")
        assert client.status == "closed"
        assert all(not worker.is_alive() for worker in client._workers)
        assert http.is_closed is owned
    finally:
        client.close()
        http.close()


@pytest.mark.parametrize("owned", [False, True])
@pytest.mark.parametrize("failure", ["cancel", "error"])
async def test_failed_context_entry_closes_workers_and_owned_transport(monkeypatch, owned, failure):
    started, never = asyncio.Event(), asyncio.Event()

    async def handler(request):
        started.set()
        if failure == "error":
            raise RuntimeError("synthetic initialization failure")
        await never.wait()

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    options = {} if owned else {"http_client": http}
    if owned:
        monkeypatch.setattr("reflag.async_client.httpx.AsyncClient", lambda **kwargs: http)
    client = AsyncClient(secret_key="synthetic-test-key", sync_mode="polling", **options)

    async def enter():
        async with client:
            pytest.fail("Failed context entry must not enter the body")

    task = asyncio.create_task(enter())
    try:
        await started.wait()
        if failure == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(RuntimeError, match="synthetic initialization failure"):
                await task
        assert client.status == "closed"
        assert client._init_task.done() and client._refresh_task.done()
        assert all(worker.done() for worker in client._workers)
        assert http.is_closed is owned
    finally:
        await client.aclose()
        await http.aclose()


async def test_cancelled_initialize_waiter_keeps_shared_initialization(factory, runtime):
    if runtime != "async":
        pytest.skip("async initialization waiters")
    client, harness = factory()
    started, release = asyncio.Event(), asyncio.Event()

    async def handler(request):
        started.set()
        await release.wait()
        return harness.default

    harness.handler = handler
    first = asyncio.create_task(client.initialize())
    second = asyncio.create_task(client.initialize())
    try:
        await started.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        await second
        assert client.status == "ready"
        assert not client._init_task.cancelled()
    finally:
        release.set()
        await close(client)
        await asyncio.gather(first, second, return_exceptions=True)


@pytest.mark.parametrize("targets,expected", [((None, 2), 2), ((2, 5, 3), 5), ((None, 7, 2), 7)])
async def test_new_refresh_does_not_reuse_a_failed_operation_target(
    factory, runtime, collection, targets, expected
):
    if runtime != "async":
        pytest.skip("async refresh task scheduling")
    client, harness = factory()
    await client.initialize()
    harness.default = httpx.Response(503)
    await client.refresh_flags(9)
    assert client.flag_state_version == 1

    def handler(request):
        if request.url.params.get("waitForVersion") == str(expected):
            return response(collection, version=expected)
        return httpx.Response(304)

    harness.handler = handler
    await asyncio.gather(*(client.refresh_flags(target) for target in targets))
    assert client.flag_state_version == expected
    assert len(harness.gets) == 3  # Go directly to the highest queued target.
    assert harness.gets[-1].url.params["waitForVersion"] == str(expected)
    assert "if-none-match" not in harness.gets[-1].headers


async def test_async_shutdown_cancels_initialization_and_workers(factory, runtime):
    if runtime != "async":
        pytest.skip("async cancellation path")
    client, harness = factory()
    started, never = asyncio.Event(), asyncio.Event()

    async def handler(request):
        started.set()
        await never.wait()

    harness.handler = handler
    initial = asyncio.create_task(client.initialize())
    await started.wait()
    await client.aclose()
    with pytest.raises(asyncio.CancelledError):
        await initial
    assert all(task.done() for task in client._workers)
    assert client.status == "closed"
    assert client._snapshot is None


async def test_sync_close_during_initialization_does_not_restart_workers(factory, runtime):
    if runtime != "sync":
        pytest.skip("synchronous shutdown path")
    client, harness = factory(shutdown_timeout=0.2)
    started, release = threading.Event(), threading.Event()

    def handler(request):
        started.set()
        assert release.wait(3)
        return harness.default

    harness.handler = handler
    with ThreadPoolExecutor(max_workers=1) as pool:
        initial = pool.submit(client.initialize)
        assert started.wait(3)
        await close(client)
        release.set()
        initial.result(3)
    assert client.status == "closed"
    assert client._snapshot is None
    assert all(not worker.is_alive() for worker in client._workers)


def test_close_drains_events_queued_before_initialize():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"success": True})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = Client(secret_key="synthetic-test-key", http_client=http)
        client.track("synthetic-user", "queued-before-initialize")
        client.close()
        assert len(requests) == 1 and requests[0].method == "POST"
        assert not client._events
        assert all(not worker.is_alive() for worker in client._workers)
        assert not http.is_closed


async def test_close_cleans_up_a_late_created_owned_pool(monkeypatch):
    requests = []
    started, release = threading.Event(), threading.Event()

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"success": True})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = Client(secret_key="synthetic-test-key", shutdown_timeout=0.05)
    client.track("synthetic-user", "before-initialize")

    def create(**kwargs):
        started.set()
        assert release.wait(3)
        return http

    monkeypatch.setattr("reflag.client.httpx.Client", create)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(client.flush)
        try:
            assert started.wait(2)
            before = asyncio.get_running_loop().time()
            client.close()
            assert asyncio.get_running_loop().time() - before < 0.3
            assert not http.is_closed
        finally:
            release.set()
            pending.result(2)
            client.close()
    assert http.is_closed
    assert not requests  # Do not start a POST after construction outlasted the deadline.
    await until(lambda: all(not worker.is_alive() for worker in client._workers))


async def test_async_lifecycle_rejects_cross_loop_use():
    client = AsyncClient(offline=True)
    await client.initialize()

    def other_loop():
        with pytest.raises(RuntimeError, match="owning event loop"):
            asyncio.run(client.flush())

    await asyncio.to_thread(other_loop)
    await client.aclose()


def test_sync_fork_guard(monkeypatch):
    client = Client(offline=True)
    monkeypatch.setattr("reflag._internal.core.os.getpid", lambda: client._pid + 1)
    with pytest.raises(RuntimeError, match="forking"):
        client.get_flag("flag")
