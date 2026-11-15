import logging
import subprocess
import sys
import textwrap
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from conftest import call


@pytest.mark.parametrize("configured", [False, True])
def test_library_logging_leaves_application_configuration_alone(configured):
    script = textwrap.dedent(
        f"""
        import asyncio
        import io
        import logging

        root = logging.getLogger()
        output = io.StringIO()
        if {configured!r}:
            handler = logging.StreamHandler(output)
            handler.setFormatter(logging.Formatter('%(name)s:%(levelname)s:%(message)s'))
            root.addHandler(handler)
            root.setLevel(logging.INFO)
        original_handlers = tuple(root.handlers)
        original_level = root.level

        import reflag

        sdk_logger = logging.getLogger('reflag')
        assert sdk_logger.level == logging.NOTSET
        assert sdk_logger.propagate
        assert all(isinstance(handler, logging.NullHandler) for handler in sdk_logger.handlers)

        options = dict(offline=True, flag_overrides={{'sample': 'private variant payload'}})
        with reflag.Client(**options) as client:
            assert client.get_flag('sample') is False

        async def main():
            async with reflag.AsyncClient(**options) as client:
                assert client.get_flag('sample') is False

        asyncio.run(main())
        assert tuple(root.handlers) == original_handlers
        assert root.level == original_level
        if {configured!r}:
            assert output.getvalue().count('reflag:WARNING:') == 2
            assert 'private variant payload' not in output.getvalue()
        else:
            assert output.getvalue() == ''
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert result.stderr == ""


@pytest.mark.parametrize("level", [logging.WARNING, logging.ERROR])
async def test_warnings_respect_logger_levels_and_use_lazy_redacted_messages(
    factory, caplog, level
):
    caplog.set_level(level, logger="reflag")
    client, _ = factory(offline=True, flag_overrides={"sample": "private variant payload"})
    context = {"user": {"id": "private-user", "email": "private@example.test"}}
    assert client.get_flag("sample", context=context, telemetry=False) is False
    assert client.get_flag("sample", context=context, telemetry=False) is False
    records = [record for record in caplog.records if record.name == "reflag"]
    if level == logging.ERROR:
        assert not records
    else:
        assert len(records) == 1  # Repeated warnings remain rate-limited.
        record = records[0]
        assert record.levelno == logging.WARNING
        assert record.msg == "Flag %s returned an unexpected JSON category; using default"
        assert record.args == ("sample",)
        assert record.exc_info is None
    for private in ("private variant payload", "private-user", "private@example.test"):
        assert private not in caplog.text


@pytest.mark.parametrize("adapter", [False, True])
async def test_injected_standard_logger_and_adapter(factory, caplog, adapter):
    logger = logging.getLogger("application.flags")
    caplog.set_level(logging.WARNING, logger=logger.name)
    supplied = logging.LoggerAdapter(logger, {"component": "feature-flags"}) if adapter else logger
    client, _ = factory(
        offline=True, logger=supplied, flag_overrides={"sample": "private variant payload"}
    )
    assert client.get_flag("sample", telemetry=False) is False
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.name == "application.flags"
    assert record.levelno == logging.WARNING
    assert record.args == ("sample",)
    if adapter:
        assert record.component == "feature-flags"


@pytest.mark.parametrize(
    ("outcomes", "levels", "delays"),
    [
        (["clean", "clean"], [], [10, 10]),
        (["read", "read"], [logging.DEBUG, logging.DEBUG], [10, 10]),
        (["timeout"], [logging.DEBUG], [10]),
        (["connect", "connect"], [logging.WARNING], [10, 20]),
        (["401", "401"], [logging.WARNING], [10, 20]),
        (["302"], [logging.WARNING], [10]),
        (["503"], [logging.WARNING], [10]),
        (["content-type"], [logging.WARNING], [10]),
        (["missing-content-type"], [logging.WARNING], [10]),
        (["read", "connect", "connect"], [logging.DEBUG, logging.WARNING], [10, 20, 30]),
        (["connect", "clean", "read"], [logging.WARNING, logging.DEBUG], [10, 10, 10]),
        (["shutdown"], [], []),
    ],
    ids=[
        "clean-eof",
        "stream-read-errors",
        "idle-timeout",
        "connection-errors",
        "unauthorized",
        "redirect",
        "unavailable",
        "invalid-content-type",
        "missing-content-type",
        "failed-reconnect-still-warns",
        "recovery-resets-backoff",
        "shutdown-is-silent",
    ],
)
async def test_push_logging_reconnects_and_timeouts(
    factory, runtime, monkeypatch, caplog, outcomes, levels, delays
):
    caplog.set_level(logging.DEBUG, logger="reflag")
    remaining = iter(outcomes)
    requests = []
    waits = []

    class Stream(httpx.SyncByteStream, httpx.AsyncByteStream):
        def __init__(self, outcome):
            self.outcome = outcome

        def __iter__(self):
            yield b": ping\n\n"
            if self.outcome == "shutdown":
                client._stop.set()
            if self.outcome in ("read", "shutdown"):
                raise httpx.ReadError("private transport error")
            if self.outcome == "timeout":
                raise httpx.ReadTimeout("private timeout error")

        async def __aiter__(self):
            for chunk in self:
                yield chunk

    def handle(request):
        requests.append(request)
        outcome = next(remaining)
        if outcome == "connect":
            raise httpx.ConnectError("private connection error", request=request)
        if outcome.isdigit():
            return httpx.Response(int(outcome), text="private response body")
        content_type = {"Content-Type": "text/event-stream"}
        if outcome == "content-type":
            content_type = {"Content-Type": "private-content-type"}
        elif outcome == "missing-content-type":
            content_type = {}
        return httpx.Response(200, headers=content_type, stream=Stream(outcome))

    http_cls = httpx.Client if runtime == "sync" else httpx.AsyncClient
    sse_http = http_cls(transport=httpx.MockTransport(handle))
    # Drive only the push loop, without unrelated initialization/workers.
    client, _ = factory(offline=True, sse_http_client=sse_http, fetch_timeout=1.25)
    refresh = Mock() if runtime == "sync" else AsyncMock()
    monkeypatch.setattr(client, "refresh_flags", refresh)

    def wait(delay):
        if client._stop.is_set():
            return True
        waits.append(delay)
        return len(waits) == len(outcomes)

    if runtime == "sync":
        monkeypatch.setattr(client._stop, "wait", wait)
    else:

        async def sleep(delay):
            return wait(delay)

        monkeypatch.setattr(client, "_sleep", sleep)

    try:
        await call(client, "_push_loop")
        records = [record for record in caplog.records if record.name == "reflag"]
        assert [record.levelno for record in records] == levels
        assert waits == delays
        assert len(requests) == len(outcomes)
        assert refresh.call_count == sum(
            outcome in ("clean", "read", "timeout", "shutdown") for outcome in outcomes[1:]
        )
        for record in records:
            assert record.exc_info is None
            assert "private" not in record.getMessage()
            assert record.getMessage() == (
                "Reflag push connection interrupted; reconnecting"
                if record.levelno == logging.DEBUG
                else "Reflag push connection failed; reconnecting"
            )
        for request in requests:
            assert request.extensions["timeout"] == {
                "connect": 1.25,
                "read": 90,
                "write": 1.25,
                "pool": 1.25,
            }
        assert not sse_http.is_closed
    finally:
        await call(sse_http, "close" if runtime == "sync" else "aclose")
