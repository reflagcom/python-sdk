import logging
import subprocess
import sys
import textwrap

import pytest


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
