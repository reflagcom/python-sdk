import asyncio
import threading
from copy import deepcopy

import httpx
import pytest
from conftest import call, close, response

from reflag import StaticFallback


async def until(predicate):
    async with asyncio.timeout(3):
        # The state under test belongs to either a thread or an asyncio task.
        while not predicate():  # noqa: ASYNC110
            await asyncio.sleep(0.001)


async def test_200_repeated_304_changed_200(factory, collection):
    client, harness = factory()
    harness.responses.extend(
        [
            response(collection),
            httpx.Response(304),
            httpx.Response(304),
            response(collection, version=2, etag='"v2"', value=False),
        ]
    )
    await call(client, "initialize")
    snapshot = client._snapshot
    fresh = client._fresh_at
    for _ in range(2):
        await call(client, "refresh_flags")
        assert client._snapshot is snapshot
        assert client._fresh_at > fresh
        assert client.flag_state_version == 1
    await call(client, "refresh_flags")
    assert client.get_flag("flag") is False
    assert client._snapshot is not snapshot
    assert client.flag_state_version == 2
    assert [r.headers.get("if-none-match") for r in harness.gets] == [
        None,
        'W/"v1"',
        'W/"v1"',
        'W/"v1"',
    ]
    assert "If-None-Match" not in client._headers


async def test_empty_collection_and_missing_etag(factory):
    client, harness = factory()
    empty = {"flags": [], "segments": []}
    harness.responses.extend(
        [
            response(empty),
            httpx.Response(304),
            response(empty, version=2, etag=None),
            response(empty, version=3, etag=None),
        ]
    )
    await call(client, "initialize")
    assert client.status == "ready"
    assert client.get_flags() == {}
    await call(client, "refresh_flags")
    await call(client, "refresh_flags")
    assert client._validator(None) is None
    await call(client, "refresh_flags")
    assert harness.gets[-1].headers.get("if-none-match") is None


@pytest.mark.parametrize("failure", ["http", "network", "older", "shape", "protocol"])
async def test_failed_revalidation_preserves_snapshot_freshness_and_validator(
    factory, collection, failure
):
    client, harness = factory()
    await call(client, "initialize")
    snapshot, freshness = client._snapshot, client._fresh_at
    invalid = deepcopy(collection)
    invalid["flags"] = None
    outcomes = {
        "http": httpx.Response(500),
        "network": httpx.ConnectError("private error text"),
        "older": response(collection, version=0, etag='"old"'),
        "shape": response(invalid, version=2, etag='"bad"'),
        "protocol": httpx.Response(200, json={"success": True, "protocolVersion": 1}),
    }
    harness.responses.extend([outcomes[failure], httpx.Response(304)])
    await call(client, "refresh_flags")
    assert client._snapshot is snapshot
    assert client._fresh_at == freshness
    assert client._validator(None) == 'W/"v1"'
    await call(client, "refresh_flags")
    assert harness.gets[-1].headers["if-none-match"] == 'W/"v1"'


async def test_version_target_is_unconditional_then_new_etag_is_used(factory, collection):
    client, harness = factory()
    harness.responses.extend(
        [
            response(collection),
            response(collection, version=2, etag='"v2"'),
            httpx.Response(304),
        ]
    )
    await call(client, "initialize")
    await call(client, "refresh_flags", 2)
    assert harness.gets[1].url.params["waitForVersion"] == "2"
    assert "if-none-match" not in harness.gets[1].headers
    await call(client, "refresh_flags")
    assert harness.gets[2].headers["if-none-match"] == '"v2"'
    await call(client, "refresh_flags", 1)
    assert len(harness.gets) == 3


async def test_unexpected_304_is_recovered_only_once_across_retries(factory, monkeypatch):
    monkeypatch.setattr("reflag.client.retry_delay", lambda *args: 0)
    monkeypatch.setattr("reflag.async_client.retry_delay", lambda *args: 0)
    client, harness = factory(fetch_retries=2)
    harness.default = httpx.Response(304)
    await call(client, "initialize")
    assert len(harness.gets) == 4  # initial + one recovery + two retries
    assert client.status == "degraded"
    assert client._snapshot is None
    assert client._fresh_at is None
    assert all("if-none-match" not in r.headers for r in harness.gets)


async def test_cold_304_then_success(factory, collection):
    client, harness = factory()
    harness.responses.extend([httpx.Response(304), response(collection)])
    await call(client, "initialize")
    assert client.status == "ready" and len(harness.gets) == 2


async def test_fallback_startup_and_target_304_never_claim_freshness(factory, collection):
    client, harness = factory(fallback_provider=StaticFallback({"flag": "fallback"}))
    harness.responses.extend([httpx.Response(503), httpx.Response(304), httpx.Response(304)])
    await call(client, "initialize")
    assert client.status == "fallback"
    assert client.get_flag("flag", default="") == "fallback"
    assert client._validator(None) is None
    assert client._fresh_at is None
    await call(client, "refresh_flags", 2)
    assert client.flag_state_version is None
    assert client._fresh_at is None
    assert all("if-none-match" not in r.headers for r in harness.gets)
    harness.default = response(collection, version=2)
    await call(client, "refresh_flags")
    await until(lambda: client._validator(None) is not None)
    assert client.status == "ready"


class Provider:
    def __init__(self):
        self.saves = []
        self.stored = None
        self.fail_first = False
        self.gate = None
        self.second_gate = None

    def load(self, namespace):
        return None

    def save(self, namespace, snapshot):
        position = len(self.saves)
        self.saves.append(deepcopy(snapshot))
        gate = self.gate if position == 0 else self.second_gate
        if gate is not None:
            assert gate.wait(3), "test must release the provider"
        if self.fail_first and position == 0:
            raise OSError("synthetic-private-storage-error")
        self.stored = deepcopy(snapshot)


async def test_failed_save_leaves_fetch_unconditional_until_persistence_succeeds(factory):
    provider = Provider()
    provider.fail_first = True
    client, harness = factory(fallback_provider=provider)
    await call(client, "initialize")
    await until(lambda: len(provider.saves) == 1)
    assert client._validator(None) is None
    assert client.get_flag("flag") is True
    await call(client, "refresh_flags")
    await until(lambda: client._validator(None) is not None)
    assert len(provider.saves) == 2
    assert "if-none-match" not in harness.gets[-1].headers
    harness.default = httpx.Response(304)
    await call(client, "refresh_flags")
    assert len(provider.saves) == 2


async def test_ordered_nonblocking_saves_and_late_validator_isolation(factory, collection):
    provider = Provider()
    provider.gate = threading.Event()
    provider.second_gate = threading.Event()
    client, harness = factory(fallback_provider=provider)
    try:
        await call(client, "initialize")
        await until(lambda: len(provider.saves) == 1)
        assert client.get_flag("flag") is True
        assert client._validator(None) is None
        harness.default = response(collection, version=2, value=False, etag='"v2"')
        await call(client, "refresh_flags")
        assert client.get_flag("flag") is False
        assert len(provider.saves) == 1
        provider.gate.set()
        await until(lambda: len(provider.saves) == 2)
        assert client._validator(None) is None  # A's completed save must not validate B.
        provider.second_gate.set()
        await until(lambda: client._validator(None) == '"v2"')
        assert provider.stored["flagStateVersion"] == 2
        harness.default = httpx.Response(304)
        await call(client, "refresh_flags")
        assert len(provider.saves) == 2
    finally:
        provider.gate.set()
        provider.second_gate.set()


async def test_rejected_older_response_is_never_persisted(factory, collection):
    provider = Provider()
    client, harness = factory(fallback_provider=provider)
    harness.default = response(collection, version=2)
    await call(client, "initialize")
    await until(lambda: client._validator(None) is not None)
    harness.default = response(collection, version=1)
    await call(client, "refresh_flags")
    assert len(provider.saves) == 1
    assert provider.stored["flagStateVersion"] == 2


async def test_close_clears_validator_and_late_save_cannot_restore_it(factory):
    provider = Provider()
    provider.gate = threading.Event()
    client, _ = factory(fallback_provider=provider, shutdown_timeout=0.01)
    try:
        await call(client, "initialize")
        await until(lambda: len(provider.saves) == 1)
        await close(client)
        assert client._snapshot is None
        assert provider.stored is None  # The custom synchronous I/O is still blocked.
        provider.gate.set()
        await until(lambda: provider.stored is not None)
        assert client._snapshot is None
        assert client._validator(None) is None
    finally:
        provider.gate.set()


async def test_etag_is_per_client_and_not_sent_to_bulk(factory, collection):
    first, first_http = factory()
    second, second_http = factory()
    second_http.default = response(collection, etag='"other"')
    await call(first, "initialize")
    await call(second, "initialize")
    first_http.default = second_http.default = httpx.Response(304)
    await call(first, "refresh_flags")
    await call(second, "refresh_flags")
    assert first_http.gets[-1].headers["if-none-match"] == 'W/"v1"'
    assert second_http.gets[-1].headers["if-none-match"] == '"other"'
    first.get_flag("flag")
    await call(first, "flush")
    assert "if-none-match" not in first_http.requests[-1].headers


async def test_cold_refresh_does_not_treat_machine_boot_as_a_previous_fetch(factory, monkeypatch):
    client, _ = factory(min_refresh_interval=3600)
    with monkeypatch.context() as patch:
        patch.setattr("reflag._internal.core.time.monotonic", lambda: 0)
        assert client._refresh_delay(None) == 0


async def test_target_refresh_bypasses_the_ordinary_refresh_delay(
    factory, runtime, monkeypatch, collection
):
    client, harness = factory(min_refresh_interval=3600, poll_interval=7200)
    await call(client, "initialize")
    delays = []
    with monkeypatch.context() as patch:
        if runtime == "async":
            original = client._sleep

            async def sleep(seconds):
                if seconds == 7200:
                    return await original(seconds)
                delays.append(seconds)
                return False

            patch.setattr(client, "_sleep", sleep)
        else:
            original = client._stop.wait

            def wait(seconds):
                if seconds == 7200:
                    return original(seconds)
                delays.append(seconds)
                return False

            patch.setattr(client._stop, "wait", wait)
        harness.default = response(collection, version=2)
        await call(client, "refresh_flags", 2)
    assert not any(delay > 0 for delay in delays)
    assert client.flag_state_version == 2


async def test_permanent_auth_failure_is_not_retried_and_logs_are_redacted(factory, caplog):
    client, harness = factory(fetch_retries=3)
    harness.default = httpx.Response(401, text="private response body")
    await call(client, "initialize")
    assert len(harness.gets) == 1
    assert "private response body" not in caplog.text
    assert "synthetic-test-key" not in caplog.text
