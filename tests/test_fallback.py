import os
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime
from threading import Barrier

import httpx
import pytest
from conftest import call, response
from test_revalidation import Provider, until

from reflag import FileFallback, StaticFallback


async def test_file_fallback_roundtrip_and_permissions(factory, collection, tmp_path):
    provider = FileFallback(tmp_path / "flags")
    client, harness = factory(fallback_provider=provider)
    await call(client, "initialize")
    await until(lambda: client._validator(None) is not None)
    files = list(provider.directory.glob("*.json"))
    assert len(files) == 1
    assert "synthetic-test-key" not in files[0].name
    if os.name != "nt":
        assert files[0].stat().st_mode & 0o777 == 0o600
    assert not list(provider.directory.glob("tmp*"))
    loaded = provider.load(client._namespace)
    assert loaded["schemaVersion"] == 2
    assert loaded["flags"] == collection["flags"]
    assert "etag" not in loaded
    assert provider.load("a" * 64) is None
    with pytest.raises(ValueError):
        provider.load("../../outside")

    other, other_http = factory(fallback_provider=provider)
    other_http.default = httpx.Response(503)
    await call(other, "initialize")
    assert other.status == "fallback"
    assert other.get_flag("flag") is True
    assert "if-none-match" not in other_http.gets[0].headers


def test_file_fallback_keeps_the_highest_version(tmp_path, collection):
    namespace = "a" * 64
    provider = FileFallback(tmp_path)
    other = FileFallback(tmp_path)
    snapshot = {"schemaVersion": 2, "savedAt": "2026-03-01T00:00:00Z", **collection}
    newer = dict(snapshot, flagStateVersion=3)
    provider.save(namespace, newer)

    other.save(namespace, dict(snapshot, flagStateVersion=2, savedAt="2026-03-02T00:00:00Z"))
    other.save(namespace, snapshot)
    assert provider.load(namespace) == newer

    refreshed = dict(newer, savedAt="2026-03-02T00:00:00Z")
    other.save(namespace, refreshed)
    assert provider.load(namespace) == refreshed


def test_file_fallback_serializes_concurrent_writers(tmp_path, collection):
    namespace = "a" * 64
    barrier = Barrier(8, timeout=5)

    def save(version):
        provider = FileFallback(tmp_path)
        barrier.wait()
        provider.save(
            namespace,
            {
                "schemaVersion": 2,
                "savedAt": "2026-03-01T00:00:00Z",
                **collection,
                "flagStateVersion": version,
            },
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(save, reversed(range(8))))

    assert FileFallback(tmp_path).load(namespace)["flagStateVersion"] == 7
    assert len(list(tmp_path.iterdir())) == 2  # Snapshot and persistent lock file.


def test_file_fallback_repairs_a_corrupt_snapshot(tmp_path, collection):
    namespace = "a" * 64
    path = tmp_path / f"flags-fallback-v2-{namespace}.json"
    path.write_text("{broken", encoding="utf-8")
    provider = FileFallback(tmp_path)
    snapshot = {"schemaVersion": 2, "savedAt": "2026-03-01T00:00:00Z", **collection}
    provider.save(namespace, snapshot)
    assert provider.load(namespace) == snapshot


@pytest.mark.parametrize(
    "options",
    [
        {"secret_key": "other-synthetic-key"},
        {"api_base_url": "https://other-sdk.test"},
    ],
)
async def test_file_fallback_is_isolated_by_endpoint_and_credential(factory, tmp_path, options):
    provider = FileFallback(tmp_path / "flags")
    first, _ = factory(fallback_provider=provider)
    await call(first, "initialize")
    await until(lambda: first._validator(None) is not None)
    other, harness = factory(fallback_provider=provider, **options)
    harness.default = httpx.Response(503)
    await call(other, "initialize")
    assert other._namespace != first._namespace
    assert other.status == "degraded"
    assert other.get_flag("flag") is False
    assert len(list(provider.directory.glob("*.json"))) == 1


@pytest.mark.parametrize("invalid", ["schema-1", "bad-version", "bad-date", "bad-graph"])
async def test_invalid_fallback_is_rejected(factory, collection, invalid):
    snapshot = {
        "schemaVersion": 2,
        "savedAt": datetime.now(UTC).isoformat(),
        "flagStateVersion": 1,
        **deepcopy(collection),
    }
    if invalid == "schema-1":
        snapshot["schemaVersion"] = 1
    elif invalid == "bad-version":
        snapshot["flagStateVersion"] = True
    elif invalid == "bad-date":
        snapshot["savedAt"] = "not a timestamp"
    else:
        snapshot["flags"][0]["rules"][0]["filter"] = {
            "type": "flag",
            "key": "missing",
            "variantKey": "on",
        }

    class Fallback:
        def load(self, namespace):
            return snapshot

        def save(self, namespace, snapshot):
            pytest.fail("rejected fallback must not be persisted")

    client, harness = factory(fallback_provider=Fallback())
    harness.default = httpx.Response(503)
    await call(client, "initialize")
    assert client.status == "degraded"
    assert client.get_flag("flag") is False


@pytest.mark.parametrize("version", [True, -1, 5, "bad", {}])
async def test_static_fallback_cannot_supply_a_version_that_blocks_live_updates(
    factory, collection, version
):
    snapshot = dict(StaticFallback({"flag": False}).load("unused"), flagStateVersion=version)

    class Fallback:
        def load(self, namespace):
            return snapshot

        def save(self, namespace, snapshot):
            pass

    client, harness = factory(fallback_provider=Fallback())
    harness.default = httpx.Response(503)
    await call(client, "initialize")
    assert client.status == "degraded"
    assert client.flag_state_version is None
    harness.default = response(collection)
    await call(client, "refresh_flags", 1)
    assert client.status == "ready"
    assert client.flag_state_version == 1
    assert client.get_flag("flag") is True


async def test_fallback_is_startup_only_and_static_has_no_authored_identity(factory):
    class Fallback(Provider):
        loads = 0

        def load(self, namespace):
            self.loads += 1
            return StaticFallback({"flag": False}).load(namespace)

    provider = Fallback()
    client, harness = factory(fallback_provider=provider)
    await call(client, "initialize")
    harness.default = httpx.Response(503)
    await call(client, "refresh_flags")
    assert provider.loads == 0
    assert client.get_flag("flag") is True

    other, other_http = factory(fallback_provider=StaticFallback({"flag": {"plan": "local"}}))
    other_http.default = httpx.Response(503)
    await call(other, "initialize")
    assert other.get_flag("flag", default={}) == {"plan": "local"}
    # Static values have no visibility metadata and must remain server-only.
    assert other.get_flags_for_bootstrap()["flags"] == {}
    check = other._events[-1]
    assert "evalResult" not in check


async def test_native_async_provider(factory, runtime, collection):
    if runtime != "async":
        pytest.skip("native async provider interface")

    class Fallback:
        saved = []

        async def load(self, namespace):
            return StaticFallback({"flag": "local"}).load(namespace)

        async def save(self, namespace, snapshot):
            self.saved.append(snapshot)

    provider = Fallback()
    client, harness = factory(fallback_provider=provider)
    harness.default = httpx.Response(503)
    await client.initialize()
    assert client.get_flag("flag", default="") == "local"
    harness.default = response(collection)
    await client.refresh_flags()
    await until(lambda: bool(provider.saved))
    await until(lambda: client._validator(None) is not None)
