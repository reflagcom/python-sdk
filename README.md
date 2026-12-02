# Reflag Python SDK

Typed, server-side Boolean and JSON feature flags.

## Installation

Install from PyPI:

```bash
pip install reflag
```

## Support

- Python **3.11+**, including tested Python **3.14**.
- Works with synchronous and async applications, including FastAPI.

## Getting started

Set your server-side secret key:

```bash
export REFLAG_SECRET_KEY="your-server-secret-key"
```

Create **one client per application worker** and reuse it across requests. Initialize
it at startup and close it at shutdown. The `with` block below represents that
application lifetime, not a single request.

For each request, call `client.bind(...)` with that request's user and company. Binding
is cheap and reuses the shared client.

```python
from reflag import Client

with Client() as client:
    flags = client.bind(
        {
            "user": {"id": "user-123", "email": "ada@example.com"},
            "company": {
                "id": "company-123",
                "name": "Acme",
                "attributes": {"plan": "enterprise"},
            },
        }
    )

    # Boolean flag, with False as the fallback.
    enabled = flags.get_flag("my-flag")

    # JSON flag, with an object as the fallback.
    settings = flags.get_flag("settings", default={"theme": "light"})
```

Targeting rules match on `id`, `name`, `email` and any `attributes`. Attributes are
flattened, so `attributes={"plan": "enterprise"}` is matched as the company's `plan`.

### Defaults and types

`get_flag()` returns your `default` (or `False` if you don't pass one) when:

- the flag doesn't exist, for example because of a typo in the key;
- the flag's value has a different JSON type from the default (a warning is logged);
- flag definitions haven't loaded.

The default also sets the return type for type checkers: a `bool` default returns `bool`,
a `dict` default returns `dict[str, JSONValue]`, and `str`, number and `list` defaults
work the same way.

### Startup and status

Initialization waits for the first flag definitions to load. Subsequent flag reads are
local and in-memory.

If Reflag can't be reached at startup, the client doesn't raise. Instead,
`client.status` is `"degraded"` and flag reads return their defaults, or `"fallback"` if a
[fallback provider](#fallback-providers) supplied saved definitions. Check
`client.status` in a health check if you need to know whether definitions are loaded.

### Async applications

Use `AsyncClient` with `async with` in your application's lifespan. Flag reads remain
synchronous: call `flags.get_flag(...)` without `await`. See the [FastAPI example](#fastapi)
for a complete web application.

### Forking servers and workers

A client can only be used in the process that created it; using it after a fork raises
`RuntimeError`. This affects gunicorn (especially with `--preload`), uWSGI, Celery's
prefork pool and `multiprocessing`.

Create the client inside each worker after it forks, for example in gunicorn's
`post_fork` hook or Celery's `worker_process_init` signal, and close it when the worker
exits. ASGI lifespans, as in the [FastAPI example](#fastapi), already run once per worker.

### Telemetry

Context and flag-check telemetry is enabled by default. To disable it for a bound
context, use `client.bind(context, telemetry=False)`.

Keep your secret key on the server, never in browser code.

## High performance flag targeting

The client downloads flag definitions, including their targeting rules, when it
initializes. `get_flag()` and `get_flags()` then evaluate those rules locally against the
bound context. They make no network requests and never block on Reflag, so flag reads
are fast enough for hot code paths.

Definitions are kept up to date in the background:

- **Push (default).** The client listens for updates from Reflag over server-sent events
  and refetches definitions as soon as a flag changes.
- **Polling.** Set `sync_mode="polling"` to refetch every `poll_interval` seconds
  (default 60) instead, for example when long-lived streaming connections aren't
  allowed.

Refetches use ETags, so unchanged definitions aren't downloaded again, and they're spaced
at least `min_refresh_interval` seconds (default 1) apart. If a refresh fails, the client
keeps serving the last definitions it loaded.

Telemetry is sent in the background too. Context updates and flag checks are queued in
memory, identical events within 60 seconds are deduplicated, and the queue is sent in
batches of up to `batch_size` events (default 100) at least every `batch_interval`
seconds (default 10). If more than `max_pending_events` (default 10,000) are waiting, new
events are dropped and counted in `client.dropped_events`. Closing the client sends any
remaining events, waiting at most `shutdown_timeout` seconds (default 5). Call
`client.flush()` (`await client.flush()` with `AsyncClient`) to send them sooner.

```python
from reflag import Client

client = Client(
    sync_mode="polling",
    poll_interval=30,
    batch_size=500,
    batch_interval=5,
)
```

## Fallback providers

A fallback provider lets new processes start with saved flag definitions when Reflag is
unreachable, for example during an outage or a network problem at deploy time.

Reflag stays the source of truth:

1. At startup the client always fetches live definitions first.
2. Whenever it fetches new definitions, it saves a snapshot through the provider in the
   background. Saving never delays flag reads.
3. Only if the first live fetch fails, after its retries, does the client load the saved
   snapshot. `client.status` is then `"fallback"`.
4. The client keeps trying Reflag in the background. Once live definitions load, they
   replace the fallback and `client.status` becomes `"ready"`.

A running client never needs its provider to survive an outage: it keeps the last
definitions it loaded in memory. Fallback providers aren't used in offline mode.

The first live fetch retries up to `fetch_retries` times (default 3), with each attempt
limited to `fetch_timeout` seconds (default 10). Lower these to start from the fallback
sooner when Reflag can't be reached.

### Static fallback

`StaticFallback` gives every context the same fixed values. Values can be Booleans or any
JSON value:

```python
from reflag import Client, StaticFallback

client = Client(
    fallback_provider=StaticFallback(
        {"new-dashboard": False, "dashboard-settings": {"theme": "light"}}
    ),
)
```

Static values aren't targeted, and they're left out of
[bootstrap state](#bootstrapping-browser-clients) because they carry no visibility
information.

### File fallback

`FileFallback` saves the latest definitions to a JSON file in a directory and loads them
on startup. The directory is created with owner-only permissions if it doesn't exist.

```python
from reflag import Client, FileFallback

client = Client(fallback_provider=FileFallback("/var/lib/my-app/reflag"))
```

Each snapshot file is named after a hash of the secret key and API URL, so environments
don't overwrite each other's snapshots. Files are replaced atomically, so a reader never
sees a partially written snapshot. Use a directory on persistent storage, or the
snapshot is lost when the container or machine is replaced. Several processes can share a
directory; the last one to save wins, which is harmless because they save the same
definitions.

### Custom providers

To store snapshots elsewhere, such as Redis, S3 or your database, implement `load` and
`save`. `namespace` is a hash that identifies the environment; use it as the storage key.
Treat the snapshot as an opaque JSON object: store it as is and return it unchanged.

```python
import json
from collections.abc import Mapping

from redis import Redis

from reflag import Client


class RedisFallback:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    def load(self, namespace: str) -> Mapping[str, object] | None:
        value = self._redis.get(f"reflag:flags-fallback:{namespace}")
        return None if value is None else json.loads(value)

    def save(self, namespace: str, snapshot: Mapping[str, object]) -> None:
        self._redis.set(f"reflag:flags-fallback:{namespace}", json.dumps(snapshot))


client = Client(fallback_provider=RedisFallback(Redis.from_url("redis://localhost:6379")))
```

Return `None` from `load` when there is no snapshot yet. If `load` or `save` raises, the
client logs a warning and continues without the fallback. Bound any I/O with a timeout:
`load` runs during startup, so a slow provider delays initialization.

`AsyncClient` accepts the same synchronous providers, which it runs in a worker thread,
and also providers with `async def load` and `async def save`.

### Testing fallback startup

Run your application once with a working connection, so it saves a snapshot. Then
restart it with the same configuration, but with `HTTPS_PROXY=http://127.0.0.1:9` set
so that requests to Reflag fail. The client starts from the snapshot, and
`client.status` is `"fallback"`.

Don't change `api_base_url` or `REFLAG_API_BASE_URL` to simulate an outage: the
namespace includes the API URL, so the client would look for a different snapshot.

## Testing

In offline mode the client needs no secret key, makes no network requests and sends no
telemetry. Flags return their defaults unless you override them. Set
`REFLAG_OFFLINE=true` so that application code calling `Client()` works unchanged, or pass
`offline=True`.

```python
from reflag import Client

with Client(
    offline=True,
    flag_overrides={"new-dashboard": True, "dashboard-settings": {"theme": "dark"}},
) as client:
    flags = client.bind({"company": {"id": "company-123"}})
    assert flags.get_flag("new-dashboard") is True

    # Replace the base overrides.
    client.set_flag_overrides({"new-dashboard": False})
    assert flags.get_flag("new-dashboard") is False

    # Layer scoped overrides on top; they're removed when the block exits.
    with client.override_flags(
        lambda context: {"new-dashboard": context["company"]["id"] == "company-123"}
    ):
        assert flags.get_flag("new-dashboard") is True

    client.clear_flag_overrides()
    assert flags.get_flag("new-dashboard") is False
```

Overrides map flag keys to JSON values. They can also be a function that receives the
evaluation context and returns that map. Scoped overrides from `override_flags()` take
precedence over base overrides and apply only in the current thread or async task.

Overrides apply **after evaluation**, so overriding a flag doesn't change the results of
other flags that depend on it. They also work in online mode, for example during local
development.

## Bootstrapping browser clients

To render a page with flags already evaluated, get bootstrap state on the server and pass
the whole object to the Reflag Browser SDK's `bootstrappedState` option. This requires
Browser SDK v2 or a framework SDK built on it.

```python
import json

from reflag import Client

with Client() as client:
    flags = client.bind({"user": {"id": "user-123"}, "company": {"id": "company-123"}})
    bootstrap = flags.get_flags_for_bootstrap()
    bootstrap_json = json.dumps(bootstrap)  # Embed this in the page.
```

Bootstrap state includes only flags that aren't marked secret in Reflag, plus the full
context you bound, so every user, company and other attribute in it is visible to the
browser. Bootstrap with a context that contains only what the client may see. Getting
bootstrap state doesn't record flag checks.

## FastAPI

Install the SDK and web server, then set your server-side secret key:

```bash
pip install reflag fastapi uvicorn
export REFLAG_SECRET_KEY="your-server-secret-key"
```

Create `app.py`:

```python
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request

from reflag import AsyncClient


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # One shared client per worker, initialized at startup and closed at shutdown.
    async with AsyncClient() as client:
        app.state.reflag = client
        yield


app = FastAPI(lifespan=lifespan)


@app.get("/companies/{company_id}/dashboard")
async def dashboard(company_id: str, request: Request) -> dict[str, object]:
    client: AsyncClient = request.app.state.reflag  # app.state is untyped.
    flags = client.bind({"company": {"id": company_id}})

    # Boolean flag; defaults to False.
    enabled = flags.get_flag("new-dashboard")

    # JSON flag with an object fallback.
    settings = flags.get_flag("dashboard-settings", default={"theme": "light"})

    return {
        "dashboard": "new" if enabled else "classic",
        "settings": settings,
    }
```

The shared client keeps flag definitions up to date. Flag reads are local and
synchronous, so `get_flag()` does not need `await`.
