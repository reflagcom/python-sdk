"""Reflag server SDK: synchronous and native asyncio clients for protocol v2."""

import logging

from ._version import __version__
from .async_client import AsyncBoundClient, AsyncClient
from .client import BoundClient, Client
from .fallback import AsyncFallbackProvider, FallbackProvider, FileFallback, StaticFallback
from .types import ClientStatus, CompanyContext, Context, FlagOverrides, JSONValue, UserContext

logging.getLogger(__name__).addHandler(logging.NullHandler())

__all__ = [
    "AsyncBoundClient",
    "AsyncClient",
    "AsyncFallbackProvider",
    "BoundClient",
    "Client",
    "ClientStatus",
    "CompanyContext",
    "Context",
    "FallbackProvider",
    "FileFallback",
    "FlagOverrides",
    "JSONValue",
    "StaticFallback",
    "UserContext",
    "__version__",
]
