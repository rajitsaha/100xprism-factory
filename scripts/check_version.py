#!/usr/bin/env python3
"""Check that every published version agrees before a release.

The Python package version (``src/prism_factory/__init__.py``), the npm package
version (``package.json``), and the newest ``CHANGELOG.md`` section must match.
With ``--tag vX.Y.Z`` the tag must match too. Exits 1 with a reason otherwise.

    python3 scripts/check_version.py
    python3 scripts/check_version.py --tag v0.1.0
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RELEASE = re.compile(r"^\d+\.\d+\.\d+$")


def python_version() -> str:
    text = (ROOT / "src" / "prism_factory" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if not match:
        raise SystemExit("check_version: __version__ not found in src/prism_factory/__init__.py")
    return match.group(1)


def npm_version() -> str:
    return json.loads((ROOT / "package.json").read_text(encoding="utf-8"))["version"]


def changelog_version() -> str | None:
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    match = re.search(r"^## \[(\d+\.\d+\.\d+)\]", text, re.MULTILINE)
    return match.group(1) if match else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tag", help="release tag, e.g. v0.1.0")
    args = parser.parse_args(argv)

    found = {
        "src/prism_factory/__init__.py": python_version(),
        "package.json": npm_version(),
        "CHANGELOG.md (newest release section)": changelog_version(),
    }
    if args.tag is not None:
        found["tag"] = args.tag[1:] if args.tag.startswith("v") else args.tag

    problems = []
    expected = found["src/prism_factory/__init__.py"]
    if not RELEASE.match(expected):
        problems.append(f"version {expected!r} is not X.Y.Z; this pipeline publishes final releases only")
    for source, value in found.items():
        if value != expected:
            problems.append(f"{source} has {value!r}, expected {expected!r}")

    if problems:
        for problem in problems:
            print(f"check_version: {problem}", file=sys.stderr)
        return 1
    print(f"check_version: {expected} ({', '.join(found)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
