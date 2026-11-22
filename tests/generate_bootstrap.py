"""Generate synthetic Python wire data for optional cross-SDK contract checks."""

import json
import sys
from pathlib import Path

import httpx

from reflag import Client

values = {
    "boolean": True,
    "false": False,
    "zero": 0,
    "empty-string": "",
    "empty-list": [],
    "empty-object": {},
    "null": None,
    "model": {"name": "large", "tokens": 8000},
}
collection = {
    "success": True,
    "protocolVersion": 2,
    "flagStateVersion": 17,
    "segments": [],
    "flags": [
        {
            "key": key,
            "secret": False,
            "sourceVersionId": f"source-{key}",
            "variants": {"selected": value},
            "rules": [
                {
                    "id": "default",
                    "filter": {"type": "constant", "value": True},
                    "result": {"type": "variant", "variantKey": "selected"},
                }
            ],
        }
        for key, value in {**values, "override": None}.items()
    ],
}
events = []


def handle(request: httpx.Request) -> httpx.Response:
    if request.method == "POST":
        events.extend(json.loads(request.content))
        return httpx.Response(200, json={"success": True})
    return httpx.Response(200, json=collection)


with httpx.Client(transport=httpx.MockTransport(handle)) as transport:
    with Client(
        secret_key="synthetic-test-key",
        http_client=transport,
        sync_mode="polling",
        poll_interval=3600,
        batch_interval=3600,
    ) as client:
        client.set_flag_overrides({"override": {"local": True}})
        bound = client.bind(
            {"user": {"id": "synthetic-user"}, "company": {"id": "synthetic-company"}}
        )
        bootstrap = bound.get_flags_for_bootstrap()
        assert not [event for event in client._events if event["type"] == "feature-flag-event"]
        for key in values:
            bound.get_flag(key, default=None)
        bound.get_flag("missing")
        bound.get_flag("model")  # Mismatched Boolean read must have no selection identity.
        bound.get_flag("override", default={})
        client.flush()
Path(sys.argv[1]).write_text(json.dumps(bootstrap), encoding="utf-8")
if len(sys.argv) > 2:
    Path(sys.argv[2]).write_text(json.dumps(events), encoding="utf-8")
