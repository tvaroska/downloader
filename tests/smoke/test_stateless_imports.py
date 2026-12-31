"""Smoke check verifying stateless startup and extraction without optional extras (`M0-14`/`10b`)."""

from __future__ import annotations

import importlib.metadata
import json
import pathlib
import re
import subprocess
import sys
import textwrap
import tomllib
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
_NORM_RE = re.compile(r"[-_.]+")
_EXCLUDED_STATELESS_PACKAGES = frozenset(
    {
        "redis",
        "apscheduler",
        "opentelemetry-sdk",
        "opentelemetry-exporter-otlp-proto-http",
        "opentelemetry-instrumentation-fastapi",
        "opentelemetry-instrumentation-httpx",
        "opentelemetry-instrumentation-redis",
    }
)
# FastAPI >=0.136 unconditionally imports `opentelemetry-api` (shares the `opentelemetry`
# namespace package), so block the optional OTel subpackages explicitly alongside non-closure dists.
_BLOCKED_NAMESPACE_SUBPACKAGES = (
    "opentelemetry.sdk",
    "opentelemetry.exporter",
    "opentelemetry.instrumentation",
)


def _norm_dist(name: str) -> str:
    return _NORM_RE.sub("-", name).lower()


def _stateless_closure_packages() -> set[str]:
    """Return normalized distribution names installed by `uv sync --frozen --no-dev`."""
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    pkgs_by_name: dict[str, list[dict[str, Any]]] = {}
    for pkg in lock["package"]:
        pkgs_by_name.setdefault(_norm_dist(str(pkg["name"])), []).append(pkg)

    seen_nodes: set[tuple[str, str | None]] = set()
    stack: list[tuple[str, str | None]] = [("downloader", None)]
    while stack:
        cur_name, cur_extra = stack.pop()
        if (cur_name, cur_extra) in seen_nodes:
            continue
        seen_nodes.add((cur_name, cur_extra))
        for pkg in pkgs_by_name.get(cur_name, []):
            raw_deps = (
                pkg.get("dependencies", [])
                if cur_extra is None
                else pkg.get("optional-dependencies", {}).get(cur_extra, [])
            )
            for dep in raw_deps:
                dep_name = _norm_dist(str(dep["name"]))
                stack.append((dep_name, None))
                for extra in dep.get("extra", []):
                    stack.append((dep_name, _norm_dist(str(extra))))
    return {name for name, _ in seen_nodes}


def _non_stateless_import_prefixes(stateless_pkgs: set[str]) -> list[str]:
    blocked = set(_BLOCKED_NAMESPACE_SUBPACKAGES) | {"redis", "apscheduler"}
    for mod, dists in importlib.metadata.packages_distributions().items():
        if dists and all(_norm_dist(d) not in stateless_pkgs for d in dists):
            blocked.add(mod)
    return sorted(blocked)


@pytest.mark.smoke
def test_uv_lock_stateless_closure_excludes_optional_extras() -> None:
    """Base `downloader` lockfile closure excludes Redis, APScheduler, and OTel SDK/exporters.

    Note: `opentelemetry-api` remains pulled transitively by FastAPI >=0.136.
    """
    seen = _stateless_closure_packages()
    leaked = sorted(seen & _EXCLUDED_STATELESS_PACKAGES)
    assert not leaked, f"Optional extras leaked into stateless uv.lock closure: {leaked}"


@pytest.mark.smoke
def test_stateless_startup_and_extraction_without_optional_extras() -> None:
    """Block every distribution outside the `uv.lock` stateless closure and verify app runs."""
    stateless_pkgs = _stateless_closure_packages()
    blocked_json = json.dumps(_non_stateless_import_prefixes(stateless_pkgs))
    script = f"BLOCKED = tuple({blocked_json})\n" + textwrap.dedent(
        """
        import importlib.abc
        import sys
        from unittest.mock import AsyncMock

        def _is_blocked(fullname: str) -> bool:
            return any(fullname == prefix or fullname.startswith(prefix + ".") for prefix in BLOCKED)

        class _Blocker(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if _is_blocked(fullname):
                    raise ModuleNotFoundError(
                        f"Blocked non-stateless dependency: {fullname}", name=fullname
                    )
                return None

        sys.meta_path.insert(0, _Blocker())
        for mod in list(sys.modules):
            if _is_blocked(mod):
                del sys.modules[mod]

        import uvicorn
        from fastapi.testclient import TestClient
        from downloader.config import Settings, TelemetryConfig
        from downloader.dependencies import get_http_client, get_robots_checker
        from downloader.main import app
        from downloader.telemetry import configure_telemetry
        from downloader.transformers import ocr

        _ = (ocr, uvicorn)
        html = (
            b'<html><head><meta property="og:title" content="Stateless">'
            b'<meta property="og:description" content="Check"></head>'
            b'<body><main><header><h1>Stateless</h1></header><p>Works cleanly.</p></main></body></html>'
        )
        mock_http = AsyncMock()
        mock_http.download = AsyncMock(
            return_value=(
                html,
                {
                    "url": "https://93.184.216.34/doc",
                    "status_code": 200,
                    "content_type": "text/html; charset=utf-8",
                    "size": len(html),
                    "headers": {"content-type": "text/html; charset=utf-8"},
                    "http_version": "HTTP/1.1",
                    "connection_reused": False,
                },
            )
        )
        mock_robots = AsyncMock()
        mock_robots.check_allowed = AsyncMock(return_value=None)
        app.dependency_overrides[get_http_client] = lambda: mock_http
        app.dependency_overrides[get_robots_checker] = lambda: mock_robots

        with TestClient(app) as client:
            assert client.get("/health").status_code == 200
            assert client.post("/batch", json={"urls": [{"url": "https://example.com"}]}).status_code == 503
            assert client.get("/schedules").status_code == 503
            for accept in ("text/markdown", "text/plain", "text/html", "application/json"):
                resp = client.get("/https://93.184.216.34/doc", headers={"Accept": accept})
                assert resp.status_code == 200, f"{accept}: {resp.text}"
            multi = client.get(
                "/https://93.184.216.34/doc", headers={"Accept": "text/html, text/markdown"}
            )
            assert multi.status_code == 200, multi.text
            assert "Stateless" in multi.json()["text/markdown"]

        try:
            configure_telemetry(TelemetryConfig(enabled=True))
        except RuntimeError as exc:
            assert "downloader[telemetry]" in str(exc)
        else:
            raise AssertionError("Expected RuntimeError when OTEL_ENABLED=true without extras")

        _ = Settings
        print("STATELESS_OK")
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert "STATELESS_OK" in proc.stdout
