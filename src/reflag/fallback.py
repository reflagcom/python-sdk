"""Opt-in startup fallback storage. Providers must not log or store credentials."""

import inspect
import json
import os
import re
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from ._internal.compatibility import copy_json


class FallbackProvider(Protocol):
    """Synchronous providers should bound I/O; the namespace is a hash, not a key."""

    def load(self, namespace: str) -> Mapping[str, object] | None: ...
    def save(self, namespace: str, snapshot: Mapping[str, object]) -> None: ...


class AsyncFallbackProvider(Protocol):
    async def load(self, namespace: str) -> Mapping[str, object] | None: ...
    async def save(self, namespace: str, snapshot: Mapping[str, object]) -> None: ...


class StaticFallback:
    def __init__(self, flags: Mapping[str, object]) -> None:
        values = copy_json(flags)
        if not isinstance(values, dict) or any(not key for key in values):
            raise ValueError("Static fallback must be a map of nonempty keys to JSON values")
        self._flags = values

    def load(self, namespace: str) -> Mapping[str, object]:
        return {
            "schemaVersion": 2,
            "savedAt": datetime.now(UTC).isoformat(),
            "source": "static",
            "segments": [],
            "flags": [
                {
                    "key": key,
                    "sourceVersionId": f"static:{key}",
                    "variants": {"default": value},
                    "rules": [
                        {
                            "id": "default",
                            "filter": {"type": "constant", "value": True},
                            "result": {"type": "variant", "variantKey": "default"},
                        }
                    ],
                }
                for key, value in self._flags.items()
            ],
        }

    def save(self, namespace: str, snapshot: Mapping[str, object]) -> None:
        pass


class FileFallback:
    """Private, atomically replaced files. Use one writer per namespace/path.

    Atomic replacement prevents partial JSON, not stale writes between processes.
    """

    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory)

    def _path(self, namespace: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{64}", namespace):
            raise ValueError("Invalid fallback namespace")
        return self.directory / f"flags-fallback-v2-{namespace}.json"

    def load(self, namespace: str) -> Mapping[str, object] | None:
        try:
            with self._path(namespace).open(encoding="utf-8") as stream:
                value = json.load(stream)
            if not isinstance(value, dict):
                raise ValueError("Fallback snapshot must be an object")
            return value
        except FileNotFoundError:
            return None

    def save(self, namespace: str, snapshot: Mapping[str, object]) -> None:
        path = self._path(namespace)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.directory, delete=False
            ) as stream:
                temporary = stream.name
                json.dump(
                    snapshot, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":")
                )
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)


def _validate_provider(provider: object, *, allow_async: bool) -> None:
    if provider is None:
        return
    for name in ("load", "save"):
        method = getattr(provider, name, None)
        if not callable(method):
            raise TypeError("fallback_provider must implement load and save")
        if not allow_async and inspect.iscoroutinefunction(method):
            raise TypeError("Use AsyncClient with an async fallback provider")
