# Reflag Python SDK

Typed, server-side Boolean and JSON feature flags.

## Installation

Install the release candidate from PyPI:

```bash
pip install "reflag==0.1.0rc1"
```

This is a preview release; the API may change before 0.1.0.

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
    enabled = flags.get_flag("my-flag", default=False)
    settings = flags.get_flag("settings", default={"theme": "light"})
```

Replace the flag keys and IDs with your own. Reuse one client per application worker;
initialization loads definitions, and subsequent flag reads are local and in-memory.

For async applications, use `async with AsyncClient()` in the application lifespan.
Flag reads remain synchronous: do **not** await `get_flag()`.

Context/check telemetry is enabled by default; use `client.bind(context, telemetry=False)`
to opt out. Keep the secret key on the server, never in browser code.
