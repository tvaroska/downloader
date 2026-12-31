"""Unit tests for HTTP streaming limits, redirect SSRF guard, rate limiting, and JSON access logs."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from downloader.config import Settings, SSRFConfig, reload_settings
from downloader.dependencies import get_http_client, get_robots_checker
from downloader.http_client import ContentTooLargeError, HTTPClient, HTTPTimeoutError
from downloader.logging_config import CustomJsonFormatter
from downloader.main import app
from downloader.models.responses import BatchURLRequest
from downloader.ratelimit_middleware import RateLimitMiddleware, reset_rate_limiter
from downloader.services.batch_processor import process_single_url_in_batch
from downloader.validation import EgressPolicy, SSRFProtectionError


class _CountingByteStream(httpx.AsyncByteStream):
    """Async byte stream tracking how many chunks were consumed before abort."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.chunks_yielded = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            self.chunks_yielded += 1
            yield chunk


@pytest.mark.unit
class TestHTTPStreamingAndRedirectSSRF:
    """Tests for HTTPClient streaming max_download_size and redirect SSRF validation."""

    async def test_content_length_exceeding_max_download_size_aborts_before_body_read(
        self,
    ) -> None:
        body_stream = _CountingByteStream([b"x" * 64, b"y" * 64])

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Length": "5000", "Content-Type": "text/plain"},
                stream=body_stream,
                request=request,
            )

        async with HTTPClient(
            max_download_size=1024,
            transport=httpx.MockTransport(handler),
        ) as client:
            with pytest.raises(ContentTooLargeError) as exc_info:
                await client.download("https://example.com/oversized-header")

            assert exc_info.value.max_size == 1024
            assert exc_info.value.actual_size == 5000
            assert body_stream.chunks_yielded == 0

    async def test_chunked_stream_exceeding_max_download_size_aborts_mid_stream(self) -> None:
        # 5 chunks of 300 bytes = 1500 bytes > 1000 max; should abort on chunk #4 (1200 bytes)
        body_stream = _CountingByteStream([b"a" * 300 for _ in range(5)])

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Type": "application/octet-stream"},
                stream=body_stream,
                request=request,
            )

        async with HTTPClient(
            max_download_size=1000,
            transport=httpx.MockTransport(handler),
        ) as client:
            with pytest.raises(ContentTooLargeError) as exc_info:
                await client.download("https://example.com/chunked-oversized")

            assert exc_info.value.max_size == 1000
            assert exc_info.value.actual_size == 1200
            # Trailing 5th chunk is never read into memory
            assert body_stream.chunks_yielded == 4

    async def test_body_exactly_at_limit_is_accepted(self) -> None:
        limit = 1024
        exact_payload = b"x" * limit

        def stream_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/plain"},
                stream=_CountingByteStream([exact_payload[:512], exact_payload[512:]]),
                request=request,
            )

        def content_length_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Length": str(limit), "Content-Type": "text/plain"},
                stream=httpx.ByteStream(exact_payload),
                request=request,
            )

        for handler in (stream_handler, content_length_handler):
            async with HTTPClient(
                max_download_size=limit,
                transport=httpx.MockTransport(handler),
            ) as client:
                content, metadata = await client.download("https://example.com/exact-limit")
                assert content == exact_payload
                assert metadata["size"] == limit

    def test_content_too_large_maps_to_http_413_on_get_url(self, api_client: TestClient) -> None:
        mock_http = AsyncMock()
        mock_http.download.side_effect = ContentTooLargeError(max_size=1024, actual_size=4096)
        mock_robots = AsyncMock()
        mock_robots.check_allowed.return_value = None

        app.dependency_overrides[get_http_client] = lambda: mock_http
        app.dependency_overrides[get_robots_checker] = lambda: mock_robots
        try:
            resp = api_client.get("/https://example.com/huge.bin")
            assert resp.status_code == 413
            detail = resp.json()["detail"]
            assert detail["success"] is False
            assert detail["error_type"] == "content_too_large"
            assert "1024" in detail["error"]
        finally:
            app.dependency_overrides.pop(get_http_client, None)
            app.dependency_overrides.pop(get_robots_checker, None)

    async def test_content_too_large_maps_to_413_in_batch_item(self) -> None:
        mock_http = AsyncMock()
        mock_http.download.side_effect = ContentTooLargeError(max_size=2048, actual_size=8192)
        mock_robots = AsyncMock()
        mock_robots.check_allowed.return_value = None

        res = await process_single_url_in_batch(
            url_request=BatchURLRequest(url="https://example.com/huge", format="text"),
            default_format="text",
            timeout=10,
            request_id="req-413",
            http_client=mock_http,
            pdf_semaphore=asyncio.Semaphore(1),
            robots_checker=mock_robots,
        )
        assert res.success is False
        assert res.status_code == 413
        assert res.error_type == "content_too_large"

    @pytest.mark.parametrize(
        "redirect_target",
        [
            "http://169.254.169.254/latest/meta-data",
            "http://127.0.0.1:8080/internal",
            "//10.0.0.1/private-admin",
        ],
    )
    async def test_redirect_ssrf_targets_blocked(self, redirect_target: str) -> None:
        hop_targets_reached: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hop_targets_reached.append(str(request.url))
            if str(request.url) == "https://example.com/start":
                return httpx.Response(
                    302,
                    headers={"Location": redirect_target},
                    request=request,
                )
            return httpx.Response(200, stream=httpx.ByteStream(b"secret"), request=request)

        async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(SSRFProtectionError):
                await client.download("https://example.com/start")

            # Private/metadata redirect target was never fetched!
            assert hop_targets_reached == ["https://example.com/start"]

    async def test_safe_public_redirect_succeeds(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == "https://example.com/old":
                return httpx.Response(
                    301,
                    headers={"Location": "/new-destination"},
                    request=request,
                )
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html"},
                stream=httpx.ByteStream(b"<html>Redirected safely</html>"),
                request=request,
            )

        async with HTTPClient(transport=httpx.MockTransport(handler)) as client:
            content, meta = await client.download("https://example.com/old")
            assert content == b"<html>Redirected safely</html>"
            assert meta["url"] == "https://example.com/new-destination"

    async def test_total_deadline_aborts_slow_drip_body_and_redirect_sleeps(self) -> None:
        """Total download budget aborts slow-drip bodies and redirect policy sleeps (`A-4`)."""
        import time

        client_disconnected = asyncio.Event()

        async def _slow_drip_server(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            try:
                await reader.readuntil(b"\r\n\r\n")
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/plain\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n"
                )
                await writer.drain()
                for _ in range(20):
                    await asyncio.sleep(0.06)
                    writer.write(b"10\r\n0123456789abcdef\r\n")
                    await writer.drain()
                writer.write(b"0\r\n\r\n")
                await writer.drain()
            except OSError:
                client_disconnected.set()
            finally:
                writer.close()

        server = await asyncio.start_server(_slow_drip_server, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        loopback_policy = EgressPolicy(
            Settings(ssrf=SSRFConfig(block_private_ips=False, resolve_dns=False))
        )
        try:
            # Each chunk arrives in 60ms (< 200ms socket timeout), but total exceeds 200ms.
            async with HTTPClient(
                timeout=0.2,
                transport=httpx.AsyncHTTPTransport(),
                egress_policy=loopback_policy,
            ) as client:
                started = time.monotonic()
                with pytest.raises(HTTPTimeoutError, match="timed out"):
                    await client.download(f"http://127.0.0.1:{port}/drip")
                elapsed = time.monotonic() - started
                assert elapsed < 0.8
        finally:
            server.close()
            await server.wait_closed()

        # Redirect crawl-delay policy sleep is also bounded by the same total deadline
        async def _slow_redirect_policy(_src: str, _dst: str) -> None:
            await asyncio.sleep(1.0)

        def _redirect_handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "example.com":
                return httpx.Response(
                    302,
                    headers={"Location": "https://test.com/landing"},
                    request=request,
                )
            return httpx.Response(200, stream=httpx.ByteStream(b"ok"), request=request)

        async with HTTPClient(
            timeout=0.15,
            transport=httpx.MockTransport(_redirect_handler),
            redirect_policy=_slow_redirect_policy,
        ) as redir_client:
            with pytest.raises(HTTPTimeoutError, match="timed out"):
                await redir_client.download("https://example.com/hop")


@pytest.mark.unit
class TestRateLimitMiddlewareEnforcement:
    """Tests for active RateLimitMiddleware 429 enforcement, headers, and path matching."""

    def test_download_path_matches_download_limit(self) -> None:
        mini_app = FastAPI()
        mw = RateLimitMiddleware(mini_app)

        settings = mw._active_settings()
        assert mw._classify_path("/https://example.com") == (
            "download",
            settings.ratelimit.download_limit,
        )
        assert mw._classify_path("/https://example.com/path/to/article") == (
            "download",
            settings.ratelimit.download_limit,
        )
        assert mw._classify_path("/health") == ("status", settings.ratelimit.status_limit)
        assert mw._classify_path("/metrics/live") == ("status", settings.ratelimit.status_limit)
        assert mw._classify_path("/batch") == ("batch", settings.ratelimit.batch_limit)
        assert mw._classify_path("/jobs/abc/status") == ("status", settings.ratelimit.status_limit)
        assert mw._classify_path("/schedules") == ("default", settings.ratelimit.default_limit)

    def test_enforces_http_429_retry_after_and_ratelimit_headers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("RATELIMIT_ENABLED", "true")
        monkeypatch.setenv("RATELIMIT_DOWNLOAD_LIMIT", "2/minute")
        monkeypatch.setenv("RATELIMIT_HEADERS_ENABLED", "true")
        monkeypatch.delenv("REDIS_URI", raising=False)
        reload_settings()

        mock_http = AsyncMock()
        mock_http.download.return_value = (
            b"<html>ok</html>",
            {
                "url": "https://example.com",
                "status_code": 200,
                "content_type": "text/html",
                "size": 15,
                "headers": {"content-type": "text/html"},
            },
        )
        mock_robots = AsyncMock()
        mock_robots.check_allowed.return_value = None

        app.dependency_overrides[get_http_client] = lambda: mock_http
        app.dependency_overrides[get_robots_checker] = lambda: mock_robots
        try:
            with TestClient(app, raise_server_exceptions=False) as client:
                r1 = client.get("/https://example.com")
                assert r1.status_code == 200
                assert r1.headers["X-RateLimit-Limit"] == "2"
                assert r1.headers["X-RateLimit-Remaining"] == "1"
                assert int(r1.headers["X-RateLimit-Reset"]) > 0

                r2 = client.get("/https://example.com")
                assert r2.status_code == 200
                assert r2.headers["X-RateLimit-Remaining"] == "0"

                # 3rd request within window triggers HTTP 429 + Retry-After
                r3 = client.get("/https://example.com")
                assert r3.status_code == 429
                assert int(r3.headers["Retry-After"]) >= 1
                assert r3.headers["X-RateLimit-Limit"] == "2"
                assert r3.headers["X-RateLimit-Remaining"] == "0"

                detail = r3.json()["detail"]
                assert detail["success"] is False
                assert detail["error_type"] == "rate_limit_exceeded"

            # Starting a new TestClient lifespan resets in-memory rate-limit counters
            with TestClient(app, raise_server_exceptions=False) as fresh_client:
                r_fresh = fresh_client.get("/https://example.com")
                assert r_fresh.status_code == 200
        finally:
            app.dependency_overrides.pop(get_http_client, None)
            app.dependency_overrides.pop(get_robots_checker, None)
            monkeypatch.delenv("RATELIMIT_DOWNLOAD_LIMIT", raising=False)
            app.state.settings = reload_settings()
            reset_rate_limiter()


@pytest.mark.unit
class TestCustomJsonFormatterAccessFields:
    """Tests for top-level path, method, and status_code extraction on uvicorn.access."""

    def test_uvicorn_access_tuple_args_extracts_top_level_fields(self) -> None:
        formatter = CustomJsonFormatter(
            "%(timestamp)s %(level)s %(logger)s %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        record = logging.LogRecord(
            name="uvicorn.access",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg='%s - "%s %s HTTP/%s" %d',
            args=("127.0.0.1:51234", "GET", "/health?probe=readiness", "1.1", 200),
            exc_info=None,
        )
        payload = json.loads(formatter.format(record))
        assert payload["logger"] == "uvicorn.access"
        assert payload["path"] == "/health"
        assert payload["method"] == "GET"
        assert payload["status_code"] == 200

    def test_uvicorn_access_regex_fallback_extracts_top_level_fields(self) -> None:
        formatter = CustomJsonFormatter(
            "%(timestamp)s %(level)s %(logger)s %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        record = logging.LogRecord(
            name="uvicorn.access",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg='10.0.0.5:44210 - "GET /health HTTP/1.1" 200',
            args=(),
            exc_info=None,
        )
        payload = json.loads(formatter.format(record))
        assert payload["path"] == "/health"
        assert payload["method"] == "GET"
        assert payload["status_code"] == 200


@pytest.mark.unit
@pytest.mark.asyncio
async def test_upstream_header_sanitization_invalid_redirect_url_and_missing_content_type(
    api_client, env_no_auth
) -> None:
    """`A-12`: Non-Latin-1 echoed headers sanitise cleanly, invalid redirect URLs return 502, missing type defaults to octet-stream."""
    import httpx

    from downloader.dependencies import get_domain_throttle, get_http_client, get_robots_checker
    from downloader.http_client import HTTPClient, HTTPClientError
    from downloader.main import app

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/non-latin1-header":
            return httpx.Response(
                200,
                headers=[
                    (b"content-type", "text/plain; charset=utf-8; note=東京".encode()),
                ],
                stream=httpx.ByteStream(b"hello world"),
                request=request,
            )
        if path == "/missing-ct":
            return httpx.Response(
                200,
                headers=[],
                stream=httpx.ByteStream(b"\x89PNG\r\n\x1a\n\x00\x00"),
                request=request,
            )
        return httpx.Response(
            302,
            headers={"Location": "http://[::1:bad/path"},
            stream=httpx.ByteStream(b""),
            request=request,
        )

    class _AllowRobots:
        async def check_allowed(self, _url: str, _ua: str | None = None) -> float | None:
            return None

    class _NoopThrottle:
        async def wait_if_needed(self, _domain: str, _delay: float | None) -> float:
            return 0.0

    route_http = HTTPClient(transport=httpx.MockTransport(_handler))
    app.dependency_overrides[get_http_client] = lambda: route_http
    app.dependency_overrides[get_robots_checker] = lambda: _AllowRobots()
    app.dependency_overrides[get_domain_throttle] = lambda: _NoopThrottle()
    try:
        r_hdr = api_client.get(
            "/https://example.com/non-latin1-header",
            headers={"Accept": "text/plain"},
        )
        assert r_hdr.status_code == 200
        assert r_hdr.text == "hello world"
        assert "%E6%9D%B1%E4%BA%AC" in r_hdr.headers["X-Original-Content-Type"]

        r_hdr_raw = api_client.get(
            "/https://example.com/non-latin1-header",
            headers={"Accept": "*/*"},
        )
        assert r_hdr_raw.status_code == 200
        assert "%E6%9D%B1%E4%BA%AC" in r_hdr_raw.headers["content-type"]

        r_raw = api_client.get(
            "/https://example.com/missing-ct",
            headers={"Accept": "*/*"},
        )
        assert r_raw.status_code == 200
        assert r_raw.headers["content-type"] == "application/octet-stream"

        r_json = api_client.get(
            "/https://example.com/missing-ct",
            headers={"Accept": "application/json"},
        )
        assert r_json.status_code == 200
        assert r_json.json()["metadata"]["content_type"] == "application/octet-stream"

        r_bad_loc = api_client.get(
            "/https://example.com/bad-redirect",
            headers={"Accept": "text/plain"},
        )
        assert r_bad_loc.status_code == 502
        assert r_bad_loc.json()["detail"]["error_type"] == "http_error"

        with pytest.raises(HTTPClientError, match="Invalid URL"):
            await route_http.download("https://example.com/bad-redirect")
    finally:
        app.dependency_overrides.pop(get_http_client, None)
        app.dependency_overrides.pop(get_robots_checker, None)
        app.dependency_overrides.pop(get_domain_throttle, None)
        await route_http.close()
