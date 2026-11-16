"""Release metadata guards; these tests never create tags or publish packages."""

import json
from importlib.metadata import version
from pathlib import Path

import pytest
from check_release import check_release_version
from packaging.version import Version

from reflag import __version__

ROOT = Path(__file__).resolve().parents[1]


def test_release_configuration_targets_stable_releases() -> None:
    config = json.loads((ROOT / "release-please-config.json").read_text())["packages"]["."]
    assert config["versioning"] == "prerelease"
    assert config["prerelease"] is False
    assert "release-as" not in config  # Do not pin all future releases to the first stable version.


def test_release_manifest_matches_package_version() -> None:
    manifest = json.loads((ROOT / ".release-please-manifest.json").read_text())
    assert str(Version(manifest["."])) == __version__ == version("reflag")
    assert f'"{manifest["."]}"' in (ROOT / "src/reflag/_version.py").read_text()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0.1.0-rc.1", "0.1.0rc1"),
        ("0.1.0-rc.2", "0.1.0rc2"),
        ("0.1.0-rc.9", "0.1.0rc9"),
        ("0.1.0-rc.10", "0.1.0rc10"),
        ("0.1.0", "0.1.0"),
        ("0.2.0-rc.1", "0.2.0rc1"),
        ("1.0.0", "1.0.0"),
    ],
)
def test_release_marker_normalizes_to_pep440(raw: str, expected: str) -> None:
    manifest = json.loads((ROOT / ".release-please-manifest.json").read_text())
    source = (ROOT / "src/reflag/_version.py").read_text()
    source = source.replace(f'"{manifest["."]}"', f'"{raw}"', 1)
    namespace: dict[str, object] = {}
    exec(compile(source, "_version.py", "exec"), namespace)
    assert namespace["__version__"] == expected == str(Version(raw))
    assert check_release_version(f"v{raw}", expected, expected) == expected


@pytest.mark.parametrize(
    "tag",
    [
        "",
        "main",
        "refs/heads/main",
        "refs/tags/v0.1.0-rc.1",
        "0.1.0rc1",
        "v0.1.0rc1",
        "v0.1.0-rc.0",
        "v0.1.0-rc.01",
        "v00.1.0",
        "v0.1.0+local",
        "v0.1.0.dev1",
        "v0.1.0-rc.1; echo injected",
        "v0.1.0-rc.1\n",
    ],
)
def test_release_guard_rejects_non_release_tags(tag: str) -> None:
    with pytest.raises(ValueError, match="Expected a release tag"):
        check_release_version(tag, "0.1.0rc1", "0.1.0rc1")


@pytest.mark.parametrize(
    ("distribution", "sdk"),
    [
        ("0.1.0rc2", "0.1.0rc1"),
        ("0.1.0rc1", "0.1.0rc2"),
        ("0.1.0-rc.1", "0.1.0rc1"),
        ("0.1.0rc1", "0.1.0-rc.1"),
        ("0.1.0", "0.1.0"),
    ],
)
def test_release_guard_rejects_version_mismatches(distribution: str, sdk: str) -> None:
    with pytest.raises(ValueError, match="does not match"):
        check_release_version("v0.1.0-rc.1", distribution, sdk)
