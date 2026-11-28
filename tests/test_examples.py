import importlib.util
import json
import runpy
from pathlib import Path
from typing import Any

import httpx
import pytest


def _load_readme_example(heading: str, module_name: str) -> dict[str, Any]:
    readme = Path(__file__).parents[1] / "README.md"
    section = readme.read_text(encoding="utf-8").split(f"## {heading}\n", 1)[1]
    code = section.split("```python\n", 1)[1].split("```", 1)[0]
    namespace: dict[str, Any] = {"__name__": module_name}
    exec(compile(code, str(readme), "exec"), namespace)
    return namespace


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


def test_readme_getting_started_is_runnable_offline(monkeypatch):
    monkeypatch.setenv("REFLAG_OFFLINE", "true")
    namespace = _load_readme_example("Getting started", "readme_getting_started_example")
    assert namespace["enabled"] is False
    assert namespace["settings"] == {"theme": "light"}
    assert namespace["client"].status == "closed"


def test_readme_testing_example_runs_without_secret_key(monkeypatch):
    monkeypatch.delenv("REFLAG_SECRET_KEY", raising=False)
    monkeypatch.delenv("REFLAG_OFFLINE", raising=False)
    namespace = _load_readme_example("Testing", "readme_testing_example")
    assert namespace["client"].status == "closed"


def test_readme_bootstrap_example_is_runnable_offline(monkeypatch):
    monkeypatch.setenv("REFLAG_OFFLINE", "true")
    namespace = _load_readme_example("Bootstrapping browser clients", "readme_bootstrap_example")
    bootstrap = namespace["bootstrap"]
    assert bootstrap["protocolVersion"] == 2
    assert bootstrap["context"] == {"user": {"id": "user-123"}, "company": {"id": "company-123"}}
    assert json.loads(namespace["bootstrap_json"]) == bootstrap


async def test_readme_fastapi_lifespan_and_endpoint(monkeypatch):
    pytest.importorskip("fastapi")
    monkeypatch.setenv("REFLAG_OFFLINE", "true")
    namespace = _load_readme_example("FastAPI", "readme_fastapi_example")
    app = namespace["app"]

    async with app.router.lifespan_context(app):
        client = app.state.reflag
        assert client.status == "offline"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://asgi.test"
        ) as http:
            response = await http.get("/companies/company-123/dashboard")
            assert response.status_code == 200
            assert response.json() == {"dashboard": "classic", "settings": {"theme": "light"}}

            client.set_flag_overrides(
                lambda context: {
                    "new-dashboard": context["company"]["id"] == "company-123",
                    "dashboard-settings": {"theme": "dark"},
                }
            )
            response = await http.get("/companies/company-123/dashboard")
            assert response.status_code == 200
            assert response.json() == {"dashboard": "new", "settings": {"theme": "dark"}}

            response = await http.get("/companies/company-456/dashboard")
            assert response.status_code == 200
            assert response.json() == {"dashboard": "classic", "settings": {"theme": "dark"}}
            assert app.state.reflag is client

    assert client.status == "closed"
