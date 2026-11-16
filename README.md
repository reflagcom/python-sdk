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

Set your server-side secret key in the application environment:

```bash
export REFLAG_SECRET_KEY="your-server-secret-key"
```

```python
from reflag import Client

with Client() as client:
    flags = client.bind({"user": {"id": "user-123"}, "company": {"id": "company-123"}})
    enabled = flags.get_flag("my-flag")
    settings = flags.get_flag("settings", default={"theme": "light"})
```

Omitting `default` is equivalent to `default=False` and returns a `bool`.

Replace the flag keys and IDs with your own.

Create and initialize **one client per application worker** at startup, reuse it
across requests, and close it at shutdown. Do not create a new client for each request
or flag check. Use `client.bind(...)` for request-specific user/company context.
Initialization loads definitions; subsequent flag reads are local and in-memory.

For async applications, use `async with AsyncClient()` in the application lifespan.
Flag reads remain synchronous: do **not** await `get_flag()`.

Context/check telemetry is enabled by default; use `client.bind(context, telemetry=False)`
to opt out. Keep the secret key on the server, never in browser code.
