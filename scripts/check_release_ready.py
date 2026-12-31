#!/usr/bin/env python3
"""Pre-tag release readiness check blocking open live P0s and version/doc drift (`VP-1`)."""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from pathlib import Path

_OPEN_P0_RE = re.compile(r"^\s*-\s*\[\s*\]\s*.*\bP0\b")
_PENDING_LOCAL_RE = re.compile(
    r"Implemented locally\s+[—-]\s+pending\s+`?(v\d+\.\d+\.\d+(?:/v\d+\.\d+\.\d+)*)`?",
    re.IGNORECASE,
)
_VERSION_LINE_RE = re.compile(r'^__version__\s*=\s*"([^"]+)"', re.MULTILINE)
_README_VER_RE = re.compile(
    r"^##\s+(?:Security & Resource Isolation|Implementation Status)\s+\(`v([^`]+)`\)", re.MULTILINE
)


def _read_version_var(path: Path) -> str | None:
    match = _VERSION_LINE_RE.search(path.read_text(encoding="utf-8"))
    return match.group(1) if match is not None else None


def _check_manifest_versions(repo_root: Path, version: str) -> list[str]:
    errors: list[str] = []
    if _read_version_var(repo_root / "src" / "downloader" / "__init__.py") != version:
        errors.append("src/downloader/__init__.py __version__ does not match pyproject.toml")
    py_sdk = tomllib.loads(
        (repo_root / "sdks" / "python" / "pyproject.toml").read_text(encoding="utf-8")
    )
    if str(py_sdk["project"]["version"]) != version:
        errors.append("sdks/python/pyproject.toml version does not match pyproject.toml")
    py_init = repo_root / "sdks" / "python" / "src" / "downloader_sdk" / "__init__.py"
    if _read_version_var(py_init) != version:
        errors.append("sdks/python/__init__.py __version__ does not match pyproject.toml")
    # Kept in lockstep with pyproject.toml by `ship downloader` and `test_repo_hygiene.py` even while frozen.
    js_pkg = json.loads(
        (repo_root / "sdks" / "javascript" / "package.json").read_text(encoding="utf-8")
    )
    if str(js_pkg["version"]) != version:
        errors.append("sdks/javascript/package.json version does not match pyproject.toml")
    return errors


def _check_docs(repo_root: Path, version: str, *, require_changelog: bool) -> list[str]:
    errors: list[str] = []
    parts = version.split(".")
    minor_series = f"{parts[0]}.{parts[1]}.x" if len(parts) >= 2 else version

    spec_text = (repo_root / "spec" / "contracts.md").read_text(encoding="utf-8")
    if f"(service `{version}`)" not in spec_text or f'"version": "{version}"' not in spec_text:
        errors.append(f"spec/contracts.md does not advertise version {version}")
    sec_text = (repo_root / "SECURITY.md").read_text(encoding="utf-8")
    if not re.search(rf"^\|\s*{re.escape(minor_series)}\s*\|\s*:white_check_mark:", sec_text, re.M):
        errors.append(f"SECURITY.md does not mark {minor_series} as supported")
    readme_text = (repo_root / "README.md").read_text(encoding="utf-8")
    for found_ver in _README_VER_RE.findall(readme_text):
        if found_ver != version:
            errors.append(f"README.md section header cites v{found_ver} instead of v{version}")
    changelog_text = (repo_root / "CHANGELOG.md").read_text(encoding="utf-8")
    if "## [Unreleased]" not in changelog_text:
        errors.append("CHANGELOG.md is missing an '## [Unreleased]' section")
    if require_changelog and f"## [{version}]" not in changelog_text:
        errors.append(f"CHANGELOG.md is missing a heading for version [{version}]")
    return errors


def _check_open_p0s(repo_root: Path, *, tag: str | None = None) -> list[str]:
    errors: list[str] = []
    roadmap_text = (repo_root / "docs" / "roadmap.md").read_text(encoding="utf-8")
    in_milestone = False
    for lineno, line in enumerate(roadmap_text.splitlines(), 1):
        if line.startswith("## "):
            in_milestone = line.startswith("## Milestone")
            continue
        if not (in_milestone and _OPEN_P0_RE.match(line)):
            continue
        pending = _PENDING_LOCAL_RE.search(line)
        if pending is None:
            errors.append(f"docs/roadmap.md:{lineno}: open P0 item blocks release: {line[:100]}")
            continue
        if tag is not None:
            pending_tags = {part.lower() for part in pending.group(1).split("/")}
            if tag.lower() not in pending_tags:
                errors.append(f"docs/roadmap.md:{lineno}: P0 targets {pending.group(1)}, not {tag}")
    return errors


def check_release_ready(
    repo_root: Path,
    *,
    tag: str | None = None,
    require_changelog: bool = False,
) -> list[str]:
    """Return human-readable release-readiness errors (empty when ready)."""
    root_pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    version = str(root_pyproject["project"]["version"])
    errors: list[str] = []
    if tag and tag != f"v{version}":
        errors.append(f"Tag {tag!r} does not match pyproject.toml version {f'v{version}'!r}")
    errors.extend(_check_manifest_versions(repo_root, version))
    errors.extend(_check_docs(repo_root, version, require_changelog=require_changelog))
    errors.extend(_check_open_p0s(repo_root, tag=tag))
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", default="", help="Optional release tag (e.g. v0.8.9) to verify")
    parser.add_argument(
        "--require-changelog",
        action="store_true",
        help="Require a matching '## [X.Y.Z]' heading in CHANGELOG.md",
    )
    args = parser.parse_args(argv)
    repo_root = Path(__file__).resolve().parents[1]
    tag = args.tag.strip() or None
    errors = check_release_ready(
        repo_root,
        tag=tag,
        require_changelog=args.require_changelog
        or bool(tag and re.fullmatch(r"v\d+\.\d+\.\d+", tag)),
    )
    if errors:
        for err in errors:
            print(f"RELEASE CHECK FAILED: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
