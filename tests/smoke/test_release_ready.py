"""Smoke tests for the pre-tag release-readiness script (`VP-1`)."""

from __future__ import annotations

import pathlib
import shutil
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


def _load_checker():
    scripts_dir = str(REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import check_release_ready

    return check_release_ready


@pytest.mark.smoke
def test_release_ready_passes_on_current_repo() -> None:
    checker = _load_checker()
    assert checker.check_release_ready(REPO_ROOT) == []


@pytest.mark.smoke
def test_release_ready_blocks_open_p0_and_tag_mismatch(tmp_path: pathlib.Path) -> None:
    checker = _load_checker()
    for rel in (
        "pyproject.toml",
        "SECURITY.md",
        "README.md",
        "CHANGELOG.md",
        "src/downloader/__init__.py",
        "sdks/python/pyproject.toml",
        "sdks/python/src/downloader_sdk/__init__.py",
        "sdks/javascript/package.json",
        "spec/contracts.md",
        "docs/roadmap.md",
    ):
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / rel, dest)

    roadmap = tmp_path / "docs" / "roadmap.md"
    roadmap.write_text(
        "## Milestone 10a — Hotfix\n\n- [ ] **P0 Unfixed live blocker:** broken\n",
        encoding="utf-8",
    )
    errs = checker.check_release_ready(tmp_path, tag="v9.9.9", require_changelog=True)
    assert any("open P0 item" in e for e in errs)
    assert any("does not match pyproject.toml" in e for e in errs)

    # Tag mismatch on pending P0 blocks release; matching tag passes P0 check.
    roadmap.write_text(
        "## Milestone 10a — Hotfix\n\n"
        "- [ ] **P0 Pending fix:** *(Implemented locally — pending `v0.8.9` release.)*\n",
        encoding="utf-8",
    )
    old_errs = checker.check_release_ready(tmp_path, tag="v0.8.8")
    assert any("targets v0.8.9, not v0.8.8" in e for e in old_errs)
    match_errs = checker.check_release_ready(tmp_path, tag="v0.8.9")
    assert not any("targets v0.8.9" in e or "open P0 item" in e for e in match_errs)

    sec = tmp_path / "SECURITY.md"
    sec.write_text(sec.read_text(encoding="utf-8").replace(":white_check_mark:", ":x:"), "utf-8")
    assert any("SECURITY.md does not mark" in e for e in checker.check_release_ready(tmp_path))
