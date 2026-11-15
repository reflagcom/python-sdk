import asyncio
import json
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from conftest import call, close, response

from reflag import AsyncClient, Client
from reflag.context import normalize_context


@pytest.mark.parametrize("cls", [Client, AsyncClient])
def test_constructor_is_lazy_and_offline_reads(cls):
    client = cls(offline=True, flag_overrides={"enabled": True, "zero": 0, "empty": {}})
    assert client.status == "new"
    assert client.get_flag("enabled") is True
    assert client.get_flag("zero", default=12) == 0
    assert client.get_flag("empty", default={"fallback": 1}) == {}
    assert client._http is None
    assert not client._events


async def test_initialization_and_native_values(factory, collection):
    client, harness = factory()
    harness.default = response(collection, value={"name": "large", "tokens": 8000})
    await asyncio.gather(call(client, "initialize"), call(client, "initialize"))
    assert len(harness.gets) == 1
    assert client.status == "ready"
    assert client.get_flag("flag") is False
    assert client.get_flag("flag", default={}) == {"name": "large", "tokens": 8000}
    assert client.get_flag("flag", default=None) == {"name": "large", "tokens": 8000}
    assert len(harness.gets) == 1
    value = client.get_flag("flag", default={})
    value["name"] = "mutated"
    assert client.get_flag("flag", default={})["name"] == "large"
    definitions = client.get_flag_definitions()
    definitions["flags"][0]["variants"]["on"] = "mutated"
    assert client.get_flag("flag", default={})["name"] == "large"


@pytest.mark.parametrize(
    "value,default,expected",
    [
        (False, True, False),
        (0, 10, 0),
        ("", "fallback", ""),
        ([], ["fallback"], []),
        ({}, {"fallback": 1}, {}),
        (None, {"fallback": 1}, {"fallback": 1}),
        (None, None, None),
        (1, False, False),
        (True, 10, 10),
        ("false", False, False),
        (1.25, 10, 1.25),
    ],
)
async def test_falsy_and_category_defaults(factory, collection, value, default, expected):
    client, harness = factory()
    harness.default = response(collection, value=value)
    await call(client, "initialize")
    result = client.get_flag("flag", default=default)
    assert result == expected and type(result) is type(expected)


async def test_overrides_do_not_mutate_default_or_context(factory):
    client, _ = factory(offline=True)
    await call(client, "initialize")
    default = {"nested": []}
    result = client.get_flag("missing", default=default)
    result["nested"].append(1)
    assert default == {"nested": []}
    context = {"user": {"id": 42, "attributes": {"role": "admin"}}}
    bound = client.bind(context)
    context["user"]["id"] = "changed"
    assert bound.context == {"user": {"id": "42", "role": "admin"}}
    context_copy = bound.context
    context_copy["user"]["id"] = "changed-again"
    assert bound.context["user"]["id"] == "42"
    client.set_flag_overrides(lambda ctx: {"admin": ctx.get("user", {}).get("role") == "admin"})
    assert bound.get_flag("admin") is True


async def test_contextvar_override_isolation(factory):
    client, _ = factory(offline=True, flag_overrides={"flag": "base"})
    await call(client, "initialize")

    async def task(value):
        with client.override_flags({"flag": value}):
            await asyncio.sleep(0)
            assert client.get_flag("flag", default="") == value
            with client.override_flags({"flag": "inner"}):
                assert client.get_flag("flag", default="") == "inner"
            assert client.get_flag("flag", default="") == value

    await asyncio.gather(task("first"), task("second"))
    assert client.get_flag("flag", default="") == "base"
    with ThreadPoolExecutor(max_workers=2) as pool:

        def thread(value):
            with client.override_flags({"flag": value}):
                return client.get_flag("flag", default="")

        assert list(pool.map(thread, ["one", "two"])) == ["one", "two"]
    client.clear_flag_overrides()
    assert client.get_flag("flag") is False


async def test_telemetry_identity_defaults_bootstrap_and_suppression(factory, collection):
    client, harness = factory()
    harness.default = response(collection, value={"name": "large"})
    await call(client, "initialize")
    context = {"user": {"id": "u"}, "company": {"id": "c"}}
    bound = client.bind(context, active=False)
    bootstrap = bound.get_flags_for_bootstrap()
    assert json.loads(json.dumps(bootstrap)) == bootstrap
    assert bootstrap["protocolVersion"] == 2
    assert bootstrap["context"] == context
    assert bootstrap["flags"]["flag"]["variantKey"] == "on"
    assert not [e for e in client._events if e["type"] == "feature-flag-event"]
    assert bound.get_flag("flag", default={}) == {"name": "large"}
    assert bound.get_flag("flag") is False  # Type mismatch is not an authored selection.
    await call(client, "flush")
    checks = [e for e in harness.events if e["type"] == "feature-flag-event"]
    assert len(checks) == 2
    assert checks[0]["evalResult"] == "on"
    assert checks[0]["sourceVersionId"] == "version-1"
    assert checks[0]["matchedRuleId"] == "default"
    assert "evalResult" not in checks[1]
    assert all(
        e["context"] == {"active": False}
        for e in harness.events
        if e["type"] != "feature-flag-event"
    )
    quiet = client.bind(context, telemetry=False)
    quiet.get_flag("flag", default={})
    await call(quiet, "track", "not-recorded")
    assert not client._events
    await call(client, "track", "u", "explicit")
    assert len(client._events) == 1


async def test_preinit_diagnostic_is_not_in_bootstrap(factory):
    client, _ = factory()
    client.get_flag("missing")
    check = client._events[-1]
    assert check["evalErrors"][0]["code"] == "CLIENT_NOT_INITIALIZED"
    assert client.get_flags_for_bootstrap()["flags"] == {}


async def test_tracking_queue_limits_dedupe_and_no_implicit_retry(factory):
    client, harness = factory(max_pending_events=3)
    await call(client, "initialize")
    await call(client, "update_user", "u", attributes={"a": True, "b": 2})
    await call(client, "update_user", "u", attributes={"b": 2, "a": True})
    await call(client, "update_user", "u", attributes={"a": 1, "b": 2})
    await call(client, "track", "u", "one")
    await call(client, "track", "u", "overflow")
    assert len(client._events) == 3
    assert client.dropped_events == 1
    harness.post_response = httpx.Response(500)
    await call(client, "flush")
    assert len([r for r in harness.requests if r.method == "POST"]) == 1
    assert not client._events


async def test_flush_only_drains_events_present_at_its_start(factory):
    client, harness = factory()
    await call(client, "initialize")
    original = harness.handle
    first = True

    def handle(request):
        nonlocal first
        result = original(request)
        if request.method == "POST" and first:
            first = False
            client._track("u", "arrived-during-flush")
        return result

    client._http._transport.handler = handle
    await call(client, "track", "u", "initial")
    await call(client, "flush")
    assert [event["event"] for event in harness.events] == ["initial"]
    assert [event["event"] for event in client._events] == ["arrived-during-flush"]


async def test_close_idempotence_and_transport_ownership(factory):
    client, _ = factory()
    await call(client, "initialize")
    transport = client._http
    await close(client)
    await close(client)
    assert client.status == "closed"
    assert not transport.is_closed
    assert client._snapshot is None
    with pytest.raises(RuntimeError, match="closed"):
        client.get_flag("flag")
    with pytest.raises(RuntimeError, match="closed"):
        await call(client, "initialize")


@pytest.mark.parametrize(
    "method,args,kwargs",
    [
        ("track", ("user", "bad\ud800"), {}),
        ("track", ("bad\ud800", "event"), {}),
        ("track", ("user", "event"), {"company_id": "bad\ud800"}),
        ("update_user", ("bad\ud800",), {}),
        ("update_company", ("bad\ud800",), {}),
    ],
)
async def test_telemetry_rejects_invalid_unicode_before_queuing(factory, method, args, kwargs):
    client, _ = factory()
    with pytest.raises(ValueError, match="Unicode"):
        await call(client, method, *args, **kwargs)
    assert not client._events


def test_context_validation_and_case_sensitivity():
    assert normalize_context({"user": {"id": 0, "Plan": "pro", "plan": "free"}}) == {
        "user": {"id": "0", "Plan": "pro", "plan": "free"}
    }
    assert normalize_context({"company": {"email": 123}}) == {"company": {"email": 123}}
    assert normalize_context({"company": {"email": None}}) == {"company": {"email": None}}
    for context in (
        {"user": {"id": True}},
        {"user": {"id": ""}},
        {"User": {}},
        {"user": {"name": 1}},
        {"other": []},
        {"user": {"attributes": [], "id": "u"}},
    ):
        with pytest.raises((ValueError, TypeError)):
            normalize_context(context)
    with pytest.raises(ValueError, match="collide"):
        normalize_context({"user": {"role": "x", "attributes": {"role": "y"}}})


@pytest.mark.parametrize("cls", [Client, AsyncClient])
def test_invalid_provider_or_transport_fails_eagerly(cls):
    with pytest.raises(TypeError):
        cls(offline=True, fallback_provider=object())
    with pytest.raises(TypeError):
        cls(offline=True, http_client=object())


def test_sync_client_rejects_native_async_provider():
    class Provider:
        async def load(self, namespace):
            return None

        async def save(self, namespace, snapshot):
            return None

    with pytest.raises(TypeError, match="AsyncClient"):
        Client(offline=True, fallback_provider=Provider())


async def test_diagnostic_warnings_remain_when_telemetry_is_suppressed(factory, collection, caplog):
    collection["flags"][0]["rules"].insert(
        0,
        {
            "id": "targeted",
            "filter": {
                "type": "context",
                "field": "company.plan",
                "operator": "IS",
                "values": ["pro"],
            },
            "result": {"type": "variant", "variantKey": "on"},
        },
    )
    client, harness = factory()
    harness.default = response(collection)
    await call(client, "initialize")
    bound = client.bind({}, telemetry=False)
    assert bound.get_flag("flag") is True
    assert "MISSING_CONTEXT_FIELD" in caplog.text
    assert not client._events
    assert not harness.events


def test_config_precedence_and_validation(monkeypatch):
    monkeypatch.setenv("REFLAG_SECRET_KEY", "synthetic-env-key")
    monkeypatch.setenv("REFLAG_OFFLINE", "true")
    monkeypatch.setenv("REFLAG_FLAGS_ENABLED", "on, overlap")
    monkeypatch.setenv("REFLAG_FLAGS_DISABLED", "overlap, off")
    client = Client(flag_overrides={"off": True})
    assert client._config.offline
    assert client.get_flags() == {"on": True, "overlap": False, "off": True}
    client.close()
    for options in (
        {"fetch_timeout": 0},
        {"fetch_retries": True},
        {"api_base_url": "file:///tmp"},
        {"max_pending_events": 0},
        {"api_base_url": "https://user:password@example.com"},
    ):
        with pytest.raises((ValueError, TypeError)):
            Client(**options)
    assert "synthetic-env-key" not in repr(client._config)
