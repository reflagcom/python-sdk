import importlib.util
import runpy
from pathlib import Path

import httpx
import pytest


def test_basic_example_is_runnable_offline(monkeypatch, capsys):
    monkeypatch.setenv("REFLAG_OFFLINE", "true")
    runpy.run_path(str(Path(__file__).parents[1] / "examples/basic.py"), run_name="__main__")
    assert "Dashboard enabled: False" in capsys.readouterr().out


async def test_fastapi_lifespan_and_real_endpoint(monkeypatch):
    pytest.importorskip("fastapi")
    monkeypatch.setenv("REFLAG_OFFLINE", "true")
    # Import the example by path, without making examples a runtime package.
    module_path = Path(__file__).parents[1] / "examples/fastapi_app.py"
    spec = importlib.util.spec_from_file_location("fastapi_example", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    async with module.lifespan(module.app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=module.app), base_url="http://asgi.test"
        ) as http:
            response = await http.get("/dashboard/synthetic-user")
        assert response.status_code == 200
        assert response.json() == {"enabled": False, "model": {"name": "small"}}
        assert module.app.state.reflag.status == "offline"
    assert module.app.state.reflag.status == "closed"
