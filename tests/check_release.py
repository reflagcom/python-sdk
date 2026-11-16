"""Validate that a release tag names the exact installed distribution and SDK."""

import re
import sys
from importlib.metadata import version

from packaging.version import Version


def check_release_version(tag: str, distribution_version: str, sdk_version: str) -> str:
    number = r"(?:0|[1-9][0-9]*)"
    if re.fullmatch(rf"v{number}\.{number}\.{number}(?:-rc\.[1-9][0-9]*)?", tag) is None:
        raise ValueError("Expected a release tag such as v0.1.0 or v0.1.0-rc.2")
    expected = str(Version(tag[1:]))
    if distribution_version != expected or sdk_version != expected:
        raise ValueError("Release tag does not match package metadata and source version")
    return expected


if __name__ == "__main__":
    from reflag import __version__

    if len(sys.argv) != 2:
        raise SystemExit("Usage: python tests/check_release.py <release-tag>")
    try:
        selected = check_release_version(sys.argv[1], version("reflag"), __version__)
    except ValueError as error:
        raise SystemExit(str(error)) from error
    print(f"Preparing reflag=={selected} from {sys.argv[1]}")
