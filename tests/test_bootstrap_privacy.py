import json
from copy import deepcopy

import httpx
import pytest
from conftest import call, response
from test_revalidation import until

from reflag import FileFallback, StaticFallback


@pytest.mark.parametrize("secret", [False, True, None, 0, 1, "false", "", {}, [], ...])
async def test_bootstrap_requires_explicit_public_visibility(factory, collection, secret):
    flag = collection["flags"][0]
    flag.pop("secret", None)
    if secret is not ...:
        flag["secret"] = secret
    client, harness = factory()
    harness.default = response(collection, value={"server": "synthetic-private-value"})
    await call(client, "initialize")
    context = {"user": {"id": "synthetic-user"}}
    bootstrap = client.bind(context, telemetry=False).get_flags_for_bootstrap()
    expected = {"flag"} if secret is False else set()
    assert set(bootstrap["flags"]) == expected
    assert bootstrap["context"] == context
    assert bootstrap["flagStateVersion"] == 1
    assert client.get_flag("flag", default={}, telemetry=False) == {
        "server": "synthetic-private-value"
    }
    assert not client._events


async def test_bootstrap_filters_overrides_without_disabling_private_dependencies(
    factory, collection
):
    public = collection["flags"][0]
    public["secret"] = False
    private = deepcopy(public)
    private.update(key="private", secret=True, variants={"on": {"server": "private"}})
    public["rules"].insert(
        0,
        {
            "id": "dependency",
            "filter": {"type": "flag", "key": "private", "variantKey": "on"},
            "result": {"type": "variant", "variantKey": "on"},
        },
    )
    collection["flags"].append(private)
    client, harness = factory()
    harness.default = response(collection)
    await call(client, "initialize")
    assert client.get_flags_for_bootstrap(telemetry=False)["flags"]["flag"]["matchedRuleId"] == (
        "dependency"
    )
    client.set_flag_overrides(
        {"flag": {"visible": [1]}, "private": "still-private", "override-only": True}
    )
    bootstrap = client.get_flags_for_bootstrap(telemetry=False)
    assert set(bootstrap["flags"]) == {"flag"}
    assert bootstrap["flags"]["flag"] == {
        "flagKey": "flag",
        "value": {"visible": [1]},
        "resolved": False,
        "ruleResults": [],
        "errors": [],
    }
    bootstrap["flags"]["flag"]["value"]["visible"].append(2)
    assert client.get_flag("flag", default={}, telemetry=False) == {"visible": [1]}
    assert client.get_flag("private", default="", telemetry=False) == "still-private"
    assert client.get_flag("override-only", telemetry=False) is True


@pytest.mark.parametrize("kind", ["flag", "segment"])
async def test_bootstrap_redacts_dependency_sources_but_preserves_server_checks(
    factory, collection, kind
):
    public = collection["flags"][0]
    public["secret"] = False
    condition = {"type": "context", "field": "company.plan", "operator": "IS", "values": ["pro"]}
    dependency = "private-dependency"
    if kind == "flag":
        private = deepcopy(public)
        private.update(key=dependency, secret=True)
        private["rules"].insert(
            0,
            {
                "id": "targeted",
                "filter": condition,
                "result": {"type": "variant", "variantKey": "on"},
            },
        )
        collection["flags"].append(private)
        reference = {"type": "flag", "key": dependency, "variantKey": "on"}
    else:
        collection["segments"].append({"key": dependency, "filter": condition})
        reference = {"type": "segment", "key": dependency}
    public["rules"].insert(
        0,
        {"id": "reference", "filter": reference, "result": {"type": "variant", "variantKey": "on"}},
    )
    client, harness = factory()
    harness.default = response(collection)
    await call(client, "initialize")
    bootstrap = client.get_flags_for_bootstrap(telemetry=False)
    assert set(bootstrap["flags"]) == {"flag"}
    error = bootstrap["flags"]["flag"]["errors"][0]
    assert error["code"] == "MISSING_CONTEXT_FIELD"
    assert "source" not in error
    assert dependency not in json.dumps(bootstrap)
    client.get_flag("flag")
    await call(client, "flush")
    check = next(event for event in harness.events if event["type"] == "feature-flag-event")
    assert check["evalErrors"][0]["source"] == {"type": kind, "key": dependency}


@pytest.mark.parametrize("old_public", [True, False])
async def test_bootstrap_visibility_uses_the_evaluated_snapshot(factory, collection, old_public):
    collection["flags"][0]["secret"] = not old_public
    client, harness = factory()
    harness.default = response(collection)
    await call(client, "initialize")
    newer = deepcopy(collection)
    newer["flags"][0]["secret"] = old_public
    changed = False

    def update_during_evaluation(context):
        nonlocal changed
        if not changed:
            changed = True
            client._accept_live(
                {"success": True, "protocolVersion": 2, "flagStateVersion": 2, **newer}
            )
        return {}

    client.set_flag_overrides(update_during_evaluation)
    bootstrap = client.get_flags_for_bootstrap(telemetry=False)
    assert bootstrap["flagStateVersion"] == 1
    assert set(bootstrap["flags"]) == ({"flag"} if old_public else set())
    bootstrap = client.get_flags_for_bootstrap(telemetry=False)
    assert bootstrap["flagStateVersion"] == 2
    assert set(bootstrap["flags"]) == (set() if old_public else {"flag"})


@pytest.mark.parametrize("legacy", [False, True])
async def test_file_fallback_preserves_visibility(factory, collection, tmp_path, legacy):
    collection["flags"][0]["secret"] = False
    private = deepcopy(collection["flags"][0])
    private.update(key="private", secret=True)
    collection["flags"].append(private)
    provider = FileFallback(tmp_path)
    client, harness = factory(fallback_provider=provider)
    harness.default = response(collection)
    await call(client, "initialize")
    await until(lambda: client._validator(None) is not None)
    saved = provider.load(client._namespace)
    assert [flag["secret"] for flag in saved["flags"]] == [False, True]
    if legacy:
        for flag in saved["flags"]:
            flag.pop("secret")
        provider.save(client._namespace, saved)
    restored, offline_http = factory(fallback_provider=provider)
    offline_http.default = httpx.Response(503)
    await call(restored, "initialize")
    assert restored.status == "fallback"
    expected = set() if legacy else {"flag"}
    assert set(restored.get_flags_for_bootstrap(telemetry=False)["flags"]) == expected
    assert restored.get_flag("private", telemetry=False) is True


@pytest.mark.parametrize("mode", ["static", "offline-override"])
async def test_unclassified_local_values_are_server_only(factory, mode):
    options = (
        {"fallback_provider": StaticFallback({"local": True})}
        if mode == "static"
        else {"offline": True, "flag_overrides": {"local": True}}
    )
    client, harness = factory(**options)
    harness.default = httpx.Response(503)
    await call(client, "initialize")
    assert client.get_flags_for_bootstrap(telemetry=False)["flags"] == {}
    assert client.get_flag("local", telemetry=False) is True
