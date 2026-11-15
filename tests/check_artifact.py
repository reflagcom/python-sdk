"""Verify wheel installation and typing in an isolated non-project environment."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

root = Path(__file__).resolve().parents[1]
(wheel,) = (root / "dist").glob("*.whl")
uv = shutil.which("uv")
if uv is None:
    raise SystemExit("uv is required to run the installed-wheel check")

smoke = """
import asyncio
import sys
from importlib.metadata import version
from importlib.resources import files
from pathlib import Path
import reflag
assert version('reflag') == reflag.__version__
assert files('reflag').joinpath('py.typed').is_file()
assert not Path(reflag.__file__).is_relative_to(Path(sys.argv[1]) / 'src')
with reflag.Client(offline=True, flag_overrides={'flag': True}) as client:
    assert client.get_flag('flag') is True
async def check():
    async with reflag.AsyncClient(offline=True, flag_overrides={'flag': True}) as client:
        assert client.get_flag('flag') is True
asyncio.run(check())
print('Installed-wheel import, metadata, py.typed and sync/async offline lifecycle passed')
"""

with tempfile.TemporaryDirectory(prefix="reflag-installed-consumer-") as directory:
    consumer = Path(directory) / "consumer.py"
    shutil.copy(root / "tests/typing/consumer.py", consumer)
    command = [
        uv,
        "run",
        "--isolated",
        "--no-project",
        "--python",
        sys.executable,
        "--with",
        str(wheel),
        "--with",
        "mypy",
        "python",
        "-I",
    ]
    environment = {**os.environ, "MYPYPATH": ""}
    subprocess.run([*command, "-c", smoke, str(root)], cwd=directory, env=environment, check=True)
    subprocess.run(
        [*command, "-m", "mypy", "--strict", str(consumer)],
        cwd=directory,
        env=environment,
        check=True,
    )
