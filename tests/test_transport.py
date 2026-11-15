import gzip
import json
import time

import httpx
import pytest
from httpx_sse import ServerSentEvent

from reflag._internal.transport import (
    DeadlineStream,
    FetchError,
    decode,
    event_version,
    retry_delay,
)


@pytest.mark.parametrize(
    "data",
    [
        "{",
        "null",
        "[]",
        json.dumps({"name": "something-else", "data": {"flagStateVersion": 2}}),
        json.dumps({"name": "flags-updated", "data": "not-json"}),
        *[
            json.dumps({"name": "flags-updated", "data": {"flagStateVersion": value}})
            for value in (None, True, -1, 1.5, 2**53, "bad")
        ],
    ],
)
def test_invalid_sse_message_is_ignored(data):
    assert event_version(ServerSentEvent(data=data)) is None


@pytest.mark.parametrize("nested", [False, True])
def test_valid_sse_message_accepts_object_and_encoded_data(nested):
    data = {"flagStateVersion": "42"}
    event = ServerSentEvent(
        data=json.dumps(
            {
                "name": "flags-updated",
                "data": json.dumps(data) if nested else data,
            }
        )
    )
    assert event_version(event) == 42
    assert event_version(ServerSentEvent(event="something-else", data=event.data)) is None


@pytest.mark.parametrize(
    ("status", "retryable"),
    [(400, False), (401, False), (408, True), (429, True), (500, True), (503, True)],
)
def test_http_error_classification_and_retry_after_are_bounded(status, retryable):
    with pytest.raises(FetchError) as result:
        decode(httpx.Response(status, headers={"Retry-After": "99999"}))
    assert result.value.retryable is retryable
    assert retry_delay(1, result.value) == 30
    assert "99999" not in str(result.value)


@pytest.mark.parametrize("expires", [False, True])
def test_deadline_stream_checks_raw_chunks_and_preserves_decoding_and_close(expires):
    deadline = None
    compressed = gzip.compress(b'{"success":true}')

    class Stream(httpx.SyncByteStream):
        closed = False

        def __iter__(self):
            nonlocal deadline
            yield compressed[:1]  # No decoded output until the gzip header has arrived.
            if expires:
                deadline = time.monotonic() - 1
            yield compressed[1:]

        def close(self):
            self.closed = True

    stream = Stream()
    response = httpx.Response(
        200, headers={"Content-Encoding": "gzip"}, stream=DeadlineStream(stream, lambda: deadline)
    )
    try:
        if expires:
            with pytest.raises(httpx.ReadTimeout, match="shutdown deadline"):
                response.read()
        else:
            response.read()
            assert decode(response) == {"success": True}
    finally:
        response.close()
    assert stream.closed


def test_deadline_stream_does_not_begin_a_read_after_expiry():
    reads = []

    class Stream(httpx.SyncByteStream):
        def __iter__(self):
            reads.append(True)
            yield b"unexpected read"

    response = httpx.Response(200, stream=DeadlineStream(Stream(), lambda: 0))
    try:
        with pytest.raises(httpx.ReadTimeout, match="shutdown deadline"):
            response.read()
        assert not reads
    finally:
        response.close()


def test_non_json_and_unsuccessful_json_are_rejected():
    for response in (
        httpx.Response(200, text="private body"),
        httpx.Response(200, json={"success": False}),
        httpx.Response(200, json=[]),
    ):
        with pytest.raises(FetchError) as result:
            decode(response)
        assert not result.value.retryable
        assert "private body" not in str(result.value)
