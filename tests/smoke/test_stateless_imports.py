"""Smoke check verifying stateless startup and extraction without optional extras (`M0-14`/`10b`)."""

from __future__ import annotations

import pathlib
import subprocess
import sys
import textwrap
import tomllib

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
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


@pytest.mark.smoke
def test_uv_lock_stateless_closure_excludes_optional_extras() -> None:
    """Base `downloader` lockfile closure excludes Redis, APScheduler, and OTel SDK/exporters.

    Note: `opentelemetry-api` remains pulled transitively by FastAPI >=0.136.
    """
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    deps_by_name: dict[str, list[str]] = {}
    for pkg in lock["package"]:
        deps = [d["name"] for d in pkg.get("dependencies", [])]
        deps_by_name.setdefault(pkg["name"], []).extend(deps)
    seen: set[str] = set()
    stack = ["downloader"]
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        stack.extend(deps_by_name.get(cur, []))
    leaked = sorted(seen & _EXCLUDED_STATELESS_PACKAGES)
    assert not leaked, f"Optional extras leaked into stateless uv.lock closure: {leaked}"


@pytest.mark.smoke
def test_stateless_startup_and_extraction_without_optional_extras() -> None:
    """Block optional extra packages and verify stateless app runs cleanly without them."""
    script = textwrap.dedent(
        """
        import importlib.abc
        import sys
        from unittest.mock import AsyncMock

        # FastAPI >=0.136 unconditionally imports `opentelemetry-api`; block all optional runtime packages.
        BLOCKED = (
            "redis",
            "apscheduler",
            "opentelemetry.sdk",
            "opentelemetry.exporter",
            "opentelemetry.instrumentation",
        )

        def _is_blocked(fullname: str) -> bool:
            return any(fullname == prefix or fullname.startswith(prefix + ".") for prefix in BLOCKED)

        class _Blocker(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if _is_blocked(fullname):
                    raise ModuleNotFoundError(f"Blocked optional extra: {fullname}", name=fullname)
                return None

        sys.meta_path.insert(0, _Blocker())
        for mod in list(sys.modules):
            if _is_blocked(mod):
                del sys.modules[mod]

        from fastapi.testclient import TestClient
        from downloader.config import Settings, TelemetryConfig
        from downloader.dependencies import get_http_client, get_robots_checker
        from downloader.main import app
        from downloader.telemetry import configure_telemetry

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
            resp = client.get("/https://93.184.216.34/doc", headers={"Accept": "text/markdown"})
            assert resp.status_code == 200, resp.text
            assert "Stateless" in resp.text and "Works cleanly." in resp.text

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
