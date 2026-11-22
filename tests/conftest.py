import inspect
import json
from collections import deque
from copy import deepcopy

import httpx
import pytest
import pytest_asyncio

from reflag import AsyncClient, Client


@pytest.fixture
def collection():
    return {
        "flags": [
            {
                "key": "flag",
                "secret": False,
                "sourceVersionId": "version-1",
                "variants": {"on": True, "off": False},
                "rules": [
                    {
                        "id": "default",
                        "filter": {"type": "constant", "value": True},
                        "result": {"type": "variant", "variantKey": "on"},
                    }
                ],
            }
        ],
        "segments": [],
    }


def response(collection, *, version=1, etag='W/"v1"', value=...):
    body = deepcopy(collection)
    if value is not ...:
        body["flags"][0]["variants"]["on"] = value
    return httpx.Response(
        200,
        json={
            "success": True,
            "protocolVersion": 2,
            "flagStateVersion": version,
            **body,
        },
        headers={"ETag": etag} if etag else {},
    )


async def call(client, method, *args, **kwargs):
    result = getattr(client, method)(*args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


async def close(client):
    await call(client, "aclose" if isinstance(client, AsyncClient) else "close")


class Harness:
    def __init__(self, collection):
        self.responses = deque()
        self.default = response(collection)
        self.requests = []
        self.events = []
        self.post_response = httpx.Response(200, json={"success": True})
        self.handler = None

    def handle(self, request):
        self.requests.append(request)
        if request.method == "POST":
            self.events.extend(json.loads(request.content))
            return self.post_response
        result = (
            self.handler(request)
            if self.handler
            else (self.responses.popleft() if self.responses else self.default)
        )
        if isinstance(result, Exception):
            raise result
        return result

    @property
    def gets(self):
        return [request for request in self.requests if request.method == "GET"]


@pytest.fixture(params=["sync", "async"])
def runtime(request):
    return request.param


@pytest_asyncio.fixture
async def factory(runtime, collection):
    clients = []
    transports = []

    def create(**options):
        harness = Harness(collection)
        cls = Client if runtime == "sync" else AsyncClient
        http_cls = httpx.Client if runtime == "sync" else httpx.AsyncClient
        transport = http_cls(transport=httpx.MockTransport(harness.handle))
        settings = {
            "secret_key": "synthetic-test-key",
            "api_base_url": "https://sdk.test/",
            "sync_mode": "polling",
            "poll_interval": 3600,
            "batch_interval": 3600,
            "fetch_retries": 0,
            "min_refresh_interval": 0,
            **options,
        }
        client = cls(http_client=transport, **settings)
        clients.append(client)
        transports.append(transport)
        return client, harness

    yield create
    for client in clients:
        await close(client)
    for transport in transports:
        await call(transport, "aclose" if runtime == "async" else "close")
