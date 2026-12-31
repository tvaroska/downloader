"""Smoke gate running the Python, JavaScript/TypeScript, and Go SDK suites (`R26`)."""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


@pytest.mark.smoke
def test_python_sdk_suite_passes() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            str(REPO_ROOT / "sdks/python/tests"),
            "-c",
            str(REPO_ROOT / "sdks/python/pyproject.toml"),
            "-q",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Python SDK tests failed:\n{proc.stdout}\n{proc.stderr}"


@pytest.mark.smoke
async def test_python_sdk_replays_real_flat_mime_and_partial_failure_responses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`M0-14`/`QA-3`: Retained Python SDK parses real flat MIME success and partial-failure maps."""
    from unittest.mock import AsyncMock, MagicMock

    import httpx

    monkeypatch.syspath_prepend(str(REPO_ROOT / "sdks/python/src"))
    from downloader_sdk import AsyncDownloaderClient, DownloaderClient

    from downloader.models.responses import ResponseMetadata
    from downloader.ports import BrowserRenderer, PDFGeneratorError
    from downloader.services.content_processor import ConversionDeps
    from downloader.services.multi_format import MultiFormatRequest, convert_multiple_formats

    html = (
        b'<html><head><meta property="og:title" content="T">'
        b'<meta property="og:description" content="D"></head>'
        b"<body><main><h1>Hello</h1><p>World</p></main></body></html>"
    )
    meta: ResponseMetadata = {
        "url": "https://example.com/doc",
        "status_code": 200,
        "content_type": "text/html; charset=utf-8",
        "size": len(html),
        "headers": {"content-type": "text/html; charset=utf-8"},
        "http_version": "HTTP/1.1",
        "connection_reused": False,
    }
    renderer = MagicMock(spec=BrowserRenderer)
    renderer.render_pdf = AsyncMock(side_effect=PDFGeneratorError("pdf boom"))
    ok_res = await convert_multiple_formats(
        MultiFormatRequest(
            url="https://example.com/doc",
            formats=["text", "markdown"],
            content=html,
            metadata=meta,
        ),
        ConversionDeps(renderer=renderer),
    )
    partial_res = await convert_multiple_formats(
        MultiFormatRequest(
            url="https://example.com/doc",
            formats=["markdown", "pdf"],
            content=html,
            metadata=meta,
        ),
        ConversionDeps(renderer=renderer),
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        payload = partial_res.body if "partial" in request.url.path else ok_res.body
        return httpx.Response(200, content=payload, headers={"content-type": "application/json"})

    with DownloaderClient("http://test.local", transport=httpx.MockTransport(_handler)) as client:
        ok_map = client.download_multi("https://example.com/ok", ["text", "markdown"])
        assert "formats" not in ok_map
        assert "Hello" in ok_map["text/plain"]
        assert "# Hello" in ok_map["text/markdown"]
        partial_map = client.download_multi("https://example.com/partial", ["markdown", "pdf"])
        assert "# Hello" in partial_map["text/markdown"]
        assert "application/pdf" in partial_map["errors"]

    async with AsyncDownloaderClient(
        "http://test.local", transport=httpx.MockTransport(_handler)
    ) as aclient:
        a_partial = await aclient.download_multi("https://example.com/partial", ["markdown", "pdf"])
        assert "application/pdf" in a_partial["errors"]


@pytest.mark.smoke
def test_javascript_sdk_suite_passes_without_untracked_build() -> None:
    if os.environ.get("CLOUDBUILD_PYTHON_ONLY") == "1":
        pytest.skip("JS SDK suite runs in dedicated sdk-js-tests Cloud Build step")
    node = shutil.which("node")
    if node is None:
        pytest.fail("node toolchain not installed in PATH")

    js_dir = REPO_ROOT / "sdks/javascript"
    dist_dir = js_dir / "dist"
    assert not dist_dir.exists(), "sdks/javascript must not rely on an untracked dist/ directory"

    proc = subprocess.run(
        [node, "--test", "test/client.test.mjs"],
        cwd=js_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"JS SDK tests failed:\n{proc.stdout}\n{proc.stderr}"

    local_tsc = js_dir / "node_modules" / ".bin" / "tsc"
    tsc = shutil.which("tsc")
    tsc_cmd: list[str] | None = (
        [str(local_tsc)] if local_tsc.is_file() else ([tsc] if tsc is not None else None)
    )
    if tsc_cmd is None:
        pytest.fail(
            "TypeScript compiler (tsc) not found in sdks/javascript/node_modules/.bin or PATH"
        )
    tc_proc = subprocess.run(
        [*tsc_cmd, "--noEmit", "-p", "tsconfig.json"],
        cwd=js_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert tc_proc.returncode == 0, f"JS SDK tsc failed:\n{tc_proc.stdout}\n{tc_proc.stderr}"


@pytest.mark.smoke
@pytest.mark.timeout(90)
def test_go_sdk_gofmt_vet_and_race_suite_pass() -> None:
    if os.environ.get("CLOUDBUILD_PYTHON_ONLY") == "1":
        pytest.skip("Go SDK suite runs in dedicated sdk-go-tests Cloud Build step")
    go_bin = shutil.which("go")
    gofmt_bin = shutil.which("gofmt")
    if go_bin is None or gofmt_bin is None:
        pytest.fail("go and gofmt toolchains must be installed in PATH")

    go_dir = REPO_ROOT / "sdks/go"
    fmt_proc = subprocess.run(
        [gofmt_bin, "-s", "-l", "."],
        cwd=go_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert fmt_proc.returncode == 0 and not fmt_proc.stdout.strip(), (
        f"Unformatted Go SDK files:\n{fmt_proc.stdout}"
    )

    gocache = pathlib.Path(tempfile.gettempdir()) / "go-build-downloader-sdk"
    gocache.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "GOCACHE": str(gocache)}
    vet_proc = subprocess.run(
        [go_bin, "vet", "./..."],
        cwd=go_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert vet_proc.returncode == 0, f"go vet failed:\n{vet_proc.stdout}\n{vet_proc.stderr}"

    test_proc = subprocess.run(
        [go_bin, "test", "-count=1", "-race", "./..."],
        cwd=go_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert test_proc.returncode == 0, (
        f"go test -race failed:\n{test_proc.stdout}\n{test_proc.stderr}"
    )
