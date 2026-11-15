"""Shared HTTP/SSE protocol rules; deliberately redact response/error bodies."""

import json
import random
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from httpx_sse import ServerSentEvent

from .definitions import is_version

# The server sends a heartbeat every 30s. Allow jitter and missed heartbeats,
# while retaining a finite timeout for dead streams.
SSE_READ_TIMEOUT = 90.0


class FetchError(Exception):
    def __init__(self, *, retryable: bool, retry_after: float | None = None) -> None:
        super().__init__("Definition fetch failed")
        self.retryable = retryable
        self.retry_after = retry_after


class DeadlineStream(httpx.SyncByteStream):
    """Check a changing shutdown deadline before HTTPX decodes each raw chunk."""

    def __init__(self, stream: httpx.SyncByteStream, deadline: Callable[[], float | None]) -> None:
        self._stream = stream
        self._deadline = deadline

    def __iter__(self) -> Iterator[bytes]:
        self._check_deadline()
        chunks = iter(self._stream)
        while True:
            self._check_deadline()
            try:
                chunk = next(chunks)
            except StopIteration:
                return
            self._check_deadline()
            yield chunk

    def _check_deadline(self) -> None:
        deadline = self._deadline()
        if deadline is not None and time.monotonic() >= deadline:
            raise httpx.ReadTimeout("Reflag shutdown deadline reached")

    def close(self) -> None:
        self._stream.close()


def decode(response: httpx.Response) -> Any:
    if not response.is_success:
        retry_after = None
        raw = response.headers.get("retry-after")
        if raw:
            try:
                retry_after = max(0.0, float(raw))
            except ValueError:
                try:
                    retry_after = max(
                        0.0, (parsedate_to_datetime(raw) - datetime.now(UTC)).total_seconds()
                    )
                except (ValueError, TypeError, OverflowError):
                    pass
        raise FetchError(
            retryable=response.status_code in (408, 429) or response.status_code >= 500,
            retry_after=retry_after,
        )
    try:
        body = response.json()
    except (ValueError, UnicodeError) as error:
        raise FetchError(retryable=False) from error
    if not isinstance(body, dict) or body.get("success") is not True:
        raise FetchError(retryable=False)
    return body


def retry_delay(attempt: int, error: FetchError | None = None) -> float:
    if error and error.retry_after is not None:
        return min(error.retry_after, 30)
    return random.uniform(0.5, 1) * float(min(2 ** min(attempt, 5), 10))


def event_version(event: ServerSentEvent) -> int | None:
    if event.event != "message":
        return None
    try:
        message = json.loads(event.data)
        if not isinstance(message, dict) or message.get("name") != "flags-updated":
            return None
        data = message.get("data")
        if isinstance(data, str):
            data = json.loads(data)
        if not isinstance(data, dict):
            return None
        version = data.get("flagStateVersion")
        if isinstance(version, str):
            version = int(version)
        return version if is_version(version) else None
    except (ValueError, TypeError):
        return None
