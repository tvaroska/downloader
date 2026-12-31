"""Stateless regression tests covering M0-01..M0-09 and Milestone 10a fixes."""

from __future__ import annotations

import asyncio
import base64
import gzip
import io
import json
import logging
import time
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import quote, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from downloader.browser.egress_proxy import BrowserEgressProxy, _rewrite_http_request_head
from downloader.browser.renderer import LocalBrowserRenderer
from downloader.config import AuthConfig, ContentConfig, RateLimitConfig, Settings
from downloader.content_converter import (
    _js_heavy_cache,
    _static_html_cache,
    convert_content,
)
from downloader.crawling.robots import _pattern_matches
from downloader.crawling.throttle import DomainThrottle
from downloader.dependencies import (
    get_browser_renderer,
    get_http_client,
    get_robots_checker,
)
from downloader.errors import classify_domain_error, log_classified_error
from downloader.http_client import HTTPClient
from downloader.main import app as main_app
from downloader.metrics import get_metrics_collector, reset_metrics_collector
from downloader.middleware import MetricsMiddleware
from downloader.ports import BrowserCapacityError, ContentTooLargeError, OCRProcessingError
from downloader.ratelimit_middleware import RateLimitMiddleware
from downloader.routes.download import router as download_router
from downloader.routes.render import router as render_router
from downloader.services.content_processor import _build_conversion_headers, _HeaderSpec
from downloader.transformers.ocr import _run_tesseract_sync
from downloader.validation import URLValidationError, redact_text_for_log, redact_url_for_log
from downloader.wire_stream import read_bounded_response_bytes

_BASE = "https://93.184.216.34/"


def _wrap_page(inner: str) -> bytes:
    return (
        '<html><head><meta property="og:title" content="Transit plan">'
        '<meta property="og:description" content="Rail"></head>'
        "<body><header>Site menu</header><nav>Global nav</nav>"
        f"{inner}<footer>Site credits</footer></body></html>"
    ).encode()


def _png_or_jpeg(kind: str) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "navy").save(buf, format=kind)
    return buf.getvalue()


def _encoded_path(name: str) -> str:
    return "/" + quote(_BASE + name, safe="").replace(".", "%2E")


_H = "<h1>Transit plan</h1>"
_P = "<p>Trains run every six minutes.</p>"
_T = "<article>Other news</article>"
_STORY = _H + _P

_TEN_LAYOUTS: list[tuple[str, str]] = [
    ("plain_article", f"<article>{_STORY}</article>"),
    ("main", f"<main>{_STORY}</main>"),
    ("role_main", f'<div role="main">{_STORY}</div>'),
    ("post_class", f'<div class="post-content">{_STORY}</div>'),
    ("body", _STORY),
    ("sidebar_before_main", f"<aside>{_T}</aside><main>{_STORY}</main>"),
    ("article_header", f"<article><header>{_H}</header>{_P}</article>"),
    ("main_header", f"<main><header>{_H}</header>{_P}</main>"),
    (
        "teaser_before_main",
        f'<section aria-label="More stories">{_T}</section><main>{_STORY}</main>',
    ),
    ("related_in_main", f'<main>{_STORY}<section aria-label="Related">{_T}</section></main>'),
]


@pytest.mark.unit
@pytest.mark.parametrize(("case_name", "inner"), _TEN_LAYOUTS)
async def test_m0_01_ten_article_layouts_preserve_story_and_strip_chrome(
    case_name: str, inner: str
) -> None:
    """`M0-01`: 10/10 synthetic layouts keep headline + body without chrome/teasers in MD & text."""
    _ = case_name
    raw = _wrap_page(inner)
    plain = convert_content(raw, "text/html; charset=utf-8", "text")
    md = convert_content(raw, "text/html; charset=utf-8", "markdown")
    for out in (plain, md):
        assert "Transit plan" in out
        assert "Trains run every six minutes." in out
        assert "Other news" not in out
        assert "Site menu" not in out
        assert "Global nav" not in out
        assert "Site credits" not in out


@pytest.mark.unit
async def test_m0_02_m0_05_m0_06_render_status_images_accept_and_one_slot() -> None:
    """`M0-02`/`M0-05`/`M0-06`/`DLS-3`/`DLS-9`: render status, image bytes, split Accept, 1-slot HTML+PDF."""
    _js_heavy_cache.clear()
    _static_html_cache.clear()
    reset_metrics_collector()
    test_app = FastAPI()
    test_app.include_router(render_router)
    test_app.include_router(download_router)

    spa = b'<html><body><div id="app">Loading...</div></body></html>'
    static = _wrap_page(f"<main>{_STORY}</main>")

    def _upstream(req: httpx.Request) -> httpx.Response:
        body = spa if req.url.path.startswith("/spa") else static
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html; charset=utf-8"},
            stream=httpx.ByteStream(body),
        )

    async def _shot(_url: str, opts: dict[str, object], **_kw: object) -> bytes:
        return _png_or_jpeg(str(opts["type"]))

    async def _pdf(url: str, *_a: object, **_kw: object) -> bytes:
        if url.endswith("/spa-race"):
            await asyncio.sleep(0.03)
        return b"%PDF-1.7 stub"

    sem = asyncio.Semaphore(1)
    checker = AsyncMock()
    checker.check_allowed.return_value = None
    test_app.dependency_overrides[get_robots_checker] = lambda: checker
    test_app.dependency_overrides[get_browser_renderer] = lambda: LocalBrowserRenderer(sem)

    async with (
        HTTPClient(transport=httpx.MockTransport(_upstream)) as http,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=test_app), base_url="http://testserver"
        ) as client,
    ):
        test_app.dependency_overrides[get_http_client] = lambda: http
        with (
            patch("downloader.pdf_generator.generate_screenshot_from_url", side_effect=_shot),
            patch("downloader.pdf_generator.generate_pdf_from_url", side_effect=_pdf),
            patch(
                "downloader.browser.renderer.render_html_with_playwright",
                new=AsyncMock(
                    return_value=_wrap_page("<main><h1>Hydrated</h1><p>Done.</p></main>")
                ),
            ),
        ):
            # 1-slot HTML + PDF hydrates HTML without racing PDF (`M0-06`/`DLS-3`).
            race = await client.get(
                _encoded_path("spa-race"), headers={"Accept": "text/html, application/pdf"}
            )
            assert race.status_code == 200
            assert race.headers["x-rendered-with-js"] == "true"
            assert race.headers["x-render-status"] == "rendered"
            assert "Hydrated" in race.json()["text/html"]
            assert race.json()["application/pdf"]

            # Static page reports not_needed even when slot is busy.
            async with sem:
                st = await client.get(
                    _encoded_path("static"), headers={"Accept": "text/html, text/markdown"}
                )
                assert st.status_code == 200
                assert st.headers["x-rendered-with-js"] == "false"
                assert st.headers["x-render-status"] == "not_needed"
                assert "Transit plan" in st.json()["text/markdown"]
                assert "Site menu" in st.json()["text/html"]

                # Busy SPA auto-fallback reports unavailable (`M0-02`) and increments skipped metric (`M0-09`).
                busy = await client.get(
                    _encoded_path("spa-busy"), headers={"Accept": "text/html, text/markdown"}
                )
                assert busy.status_code == 200
                assert busy.headers["x-rendered-with-js"] == "false"
                assert busy.headers["x-render-status"] == "unavailable"
                assert "Loading..." in busy.json()["text/markdown"]

                # Forced render while busy returns 503 + Retry-After: 5 (`DES-3`).
                forced = await client.get(
                    _encoded_path("spa-forced"),
                    headers={"Accept": "text/html, text/markdown"},
                    params={"render": "true"},
                )
                assert forced.status_code == 503
                assert forced.headers["retry-after"] == "5"

            prom = get_metrics_collector().get_prometheus_metrics()
            assert "html_rendering_skipped_total 1" in prom

            # POST /render emits X-Rendered-With-JS for pdf and screenshot too.
            for out in ("pdf", "screenshot"):
                rr = await client.post("/render", json={"url": _BASE + "r", "output": out})
                assert rr.status_code == 200
                assert rr.headers["x-rendered-with-js"] == "true"
                assert rr.headers["x-render-status"] == "rendered"

            # Per-output PNG/JPEG encoder selection in both orders and weights (`M0-05`).
            for accept in (
                "image/png, image/jpeg",
                "image/jpeg, image/png",
                "image/png;q=0.4, image/jpeg;q=1",
            ):
                sr = await client.get(_encoded_path("shots"), headers={"Accept": accept})
                assert sr.status_code == 200
                decoded = {
                    k: Image.open(io.BytesIO(base64.b64decode(v))).format
                    for k, v in sr.json().items()
                }
                assert decoded == {"image/png": "PNG", "image/jpeg": "JPEG"}

            # Split Accept headers match comma-joined header (`DLS-9`).
            split = await client.get(
                _encoded_path("static"),
                headers=[("Accept", "application/xml"), ("Accept", "text/markdown")],
            )
            joined = await client.get(
                _encoded_path("static"),
                headers=[("Accept", "application/xml, text/markdown")],
            )
            assert split.status_code == 200
            assert split.headers["content-type"] == joined.headers["content-type"]
            assert split.text == joined.text


@pytest.mark.unit
async def test_m0_03_utf8_multi_format_and_exact_budget() -> None:
    """`M0-03`: Raw UTF-8 JSON avoids ASCII bloat; exact cap passes, +1 byte returns 413."""
    test_app = FastAPI()
    test_app.include_router(download_router)
    # 1M CJK chars (~3 MB UTF-8) expands to ~12 MB if ASCII-escaped across HTML+MD, ~6 MB raw UTF-8.
    unicode_text = "山川" * 500_000
    raw_large = _wrap_page(f"<main><p>{unicode_text}</p></main>")
    raw_small = _wrap_page("<main><p>hello</p></main>")

    def _upstream(req: httpx.Request) -> httpx.Response:
        body = raw_large if req.url.path == "/large" else raw_small
        return httpx.Response(
            200, headers={"Content-Type": "text/html; charset=utf-8"}, stream=httpx.ByteStream(body)
        )

    checker = AsyncMock()
    checker.check_allowed.return_value = None
    test_app.dependency_overrides[get_robots_checker] = lambda: checker
    test_app.dependency_overrides[get_browser_renderer] = lambda: LocalBrowserRenderer()

    async with (
        HTTPClient(transport=httpx.MockTransport(_upstream)) as http,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=test_app), base_url="http://testserver"
        ) as client,
    ):
        test_app.dependency_overrides[get_http_client] = lambda: http
        resp = await client.get(
            _encoded_path("large"), headers={"Accept": "text/html, text/markdown"}
        )
        assert resp.status_code == 200
        assert len(resp.content) < 10 * 1024 * 1024
        parsed = resp.json()
        assert unicode_text in parsed["text/html"]
        assert unicode_text in parsed["text/markdown"]

        # Exact limit and limit - 1 on multi-format response cap.
        small = await client.get(
            _encoded_path("small"), headers={"Accept": "text/html, text/markdown"}
        )
        exact_len = len(small.content)
        padded_small = _wrap_page(f"<main><p>{'x' * 900}</p></main>")
        with patch.object(
            http,
            "download",
            new=AsyncMock(
                return_value=(
                    padded_small,
                    {
                        "url": _BASE + "pad",
                        "status_code": 200,
                        "content_type": "text/html; charset=utf-8",
                        "size": len(padded_small),
                        "headers": {"content-type": "text/html; charset=utf-8"},
                        "http_version": "HTTP/1.1",
                        "connection_reused": False,
                    },
                )
            ),
        ):
            base = await client.get(
                _encoded_path("pad"), headers={"Accept": "text/html, text/markdown"}
            )
            exact_len = len(base.content)
            test_app.state.settings = Settings(
                content=ContentConfig(max_multi_format_response_bytes=exact_len)
            )
            ok = await client.get(
                _encoded_path("pad"), headers={"Accept": "text/html, text/markdown"}
            )
            assert ok.status_code == 200
            test_app.state.settings = Settings(
                content=ContentConfig(max_multi_format_response_bytes=exact_len - 1)
            )
            over = await client.get(
                _encoded_path("pad"), headers={"Accept": "text/html, text/markdown"}
            )
            assert over.status_code == 413
            assert over.json()["detail"]["error_type"] == "content_too_large"
        _ = json


@pytest.mark.unit
async def test_m0_04_multi_member_gzip_stream_and_limits() -> None:
    """`M0-04`/`DLC-7`: Consecutive gzip members decode in one or many chunks; damaged/oversized fail."""
    m1 = gzip.compress(b"First half. ")
    m2 = gzip.compress(b"Second half.")

    class _FakeResp:
        def __init__(self, chunks: list[bytes]) -> None:
            self.headers = {"content-encoding": "gzip"}
            self._chunks = chunks

        async def aiter_raw(self):
            for c in self._chunks:
                yield c

    one_chunk = await read_bounded_response_bytes(
        _FakeResp([m1 + m2]),
        max_bytes=1024,
        on_too_large=lambda n: ContentTooLargeError(str(n)),
        on_decode_error=ValueError,
    )
    assert one_chunk == b"First half. Second half."

    split_chunks = await read_bounded_response_bytes(
        _FakeResp([m1[:5], m1[5:], m2[:4], m2[4:]]),
        max_bytes=1024,
        on_too_large=lambda n: ContentTooLargeError(str(n)),
        on_decode_error=ValueError,
    )
    assert split_chunks == b"First half. Second half."

    with pytest.raises(ValueError, match="Invalid gzip stream"):
        await read_bounded_response_bytes(
            _FakeResp([m1 + b"\x1f\x8bcorrupt"]),
            max_bytes=1024,
            on_too_large=lambda n: ContentTooLargeError(str(n)),
            on_decode_error=ValueError,
        )

    with pytest.raises(ValueError, match="truncated"):
        await read_bounded_response_bytes(
            _FakeResp([m1, m2[:3]]),
            max_bytes=1024,
            on_too_large=lambda n: ContentTooLargeError(str(n)),
            on_decode_error=ValueError,
        )

    with pytest.raises(ContentTooLargeError):
        await read_bounded_response_bytes(
            _FakeResp([m1 + gzip.compress(b"A" * 2000)]),
            max_bytes=500,
            on_too_large=lambda n: ContentTooLargeError(str(n)),
            on_decode_error=ValueError,
        )


@pytest.mark.unit
async def test_m0_08_independent_in_memory_throttles_admit_first_request_immediately() -> None:
    """`M0-08`: Two independent in-memory `DomainThrottle` instances each admit immediately."""
    waits = [
        await t.wait_if_needed("example.com", 2.0) for t in (DomainThrottle(), DomainThrottle())
    ]
    assert waits == [0.0, 0.0]


@pytest.mark.unit
def test_dlc_1_robots_pattern_linear_time_and_literal_percent_2a() -> None:
    """`DLC-1`: No catastrophic backtracking; `%2A` is literal `*`, not wildcard."""
    pattern = "/" + "a*" * 25 + "b"
    target = "/" + "a" * 60 + "c"
    started = time.perf_counter()
    assert _pattern_matches(pattern, target) is False
    assert (time.perf_counter() - started) < 0.1

    assert _pattern_matches("/price/%2A/info", "/price/*/info") is True
    assert _pattern_matches("/price/%2A/info", "/price/999/info") is False
    assert _pattern_matches("/exact$", "/exact") is True
    assert _pattern_matches("/exact$", "/exact/more") is False
    assert _pattern_matches("/a*$", "/a/anything") is True


@pytest.mark.unit
def test_dls_1_and_m3_duplicate_xff_and_rotating_invalid_api_keys() -> None:
    """`DLS-1` & `M3`/`DLS-12`: Duplicate XFF joined; rotating invalid keys share `unauth` bucket."""
    cfg = Settings(
        auth=AuthConfig(api_key="real-key-only"),
        ratelimit=RateLimitConfig(
            enabled=True,
            default_limit="1/minute",
            download_limit="5/minute",
            trusted_proxies=["127.0.0.1"],
        ),
    )
    probe = FastAPI()
    probe.state.settings = cfg
    probe.add_middleware(RateLimitMiddleware)

    @probe.get("/ping")
    async def _ping() -> dict[str, bool]:
        return {"ok": True}

    with TestClient(probe, client=("127.0.0.1", 50000)) as client:
        r1 = client.get(
            "/ping",
            headers=[("X-Forwarded-For", "198.51.100.1"), ("X-Forwarded-For", "203.0.113.9")],
        )
        r2 = client.get(
            "/ping",
            headers=[("X-Forwarded-For", "198.51.100.2"), ("X-Forwarded-For", "203.0.113.9")],
        )
        assert r1.status_code == 200
        assert r2.status_code == 429

        k1 = client.get(
            "/ping",
            headers={"X-Forwarded-For": "203.0.113.10", "X-API-Key": "wrong-1"},
        )
        k2 = client.get(
            "/ping",
            headers={"X-Forwarded-For": "203.0.113.10", "X-API-Key": "wrong-2"},
        )
        assert k1.status_code == 200
        assert k2.status_code == 429


@pytest.mark.unit
async def test_eng_2_dls_5_dls_6_dls_7_dls_13_and_proxy_edges(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`ENG-2`/`DLS-5`/`DLS-6`/`DLS-7`/`DLS-13`/`DLC-5`/`CORE-006` regression checks."""
    cred = "alice:" + "s3cr3tTok"
    assert redact_url_for_log(f"{cred}@example.com/p?k=secret") == "http://example.com/p"
    assert redact_url_for_log(f"redis://{cred}@redis.local:6379/0") == "redis://redis.local:6379/0"
    assert redact_url_for_log("file:///etc/passwd?k=secret#frag") == "file:///etc/passwd"
    assert redact_url_for_log(f"file://{cred}@/etc/passwd") == "file:///etc/passwd"
    env_cfg = ContentConfig.model_validate({"CONTENT_MAX_MULTI_FORMAT_BYTES": 2048})
    assert env_cfg.max_multi_format_response_bytes == 2048
    scrubbed = redact_text_for_log(f"boom fetching https://{cred}@example.com/a?t=99 now")
    assert "s3cr3tTok" not in scrubbed and "t=99" not in scrubbed
    with caplog.at_level(logging.WARNING, logger="downloader.test"):
        classified = classify_domain_error(BrowserCapacityError("busy"))
        assert classified.headers == {"Retry-After": "5"}
        log_classified_error(
            logging.getLogger("downloader.test"),
            f"{cred}@example.com/x?q=1",
            RuntimeError(f"failed https://{cred}@example.com/x?q=1"),
            classified,
        )
    assert "s3cr3tTok" not in caplog.text and "q=1" not in caplog.text

    # `DLS-6`: unknown HTTP methods map to OTHER.
    reset_metrics_collector()
    m_app = FastAPI()
    m_app.add_middleware(MetricsMiddleware)
    with TestClient(m_app) as client:
        client.request("FOOBAR_1", "/health")
        client.request("FOOBAR_2", "/health")
    keys = set(get_metrics_collector()._performance_metrics)
    assert "OTHER_/health" in keys
    assert not any("FOOBAR" in k for k in keys)

    # `DLS-7`: Pillow/pytesseract TypeError -> OCRProcessingError (422).
    ico_buf = io.BytesIO()
    Image.new("RGBA", (16, 16), "red").save(ico_buf, format="ICO")
    with patch(
        "downloader.transformers.ocr.pytesseract.image_to_string",
        side_effect=TypeError("Unsupported image format"),
    ):
        with pytest.raises(OCRProcessingError):
            _run_tesseract_sync(ico_buf.getvalue(), "eng", 5.0, 1_000_000)

    # `DLS-13`: IDN hostname punycoded before Latin-1 header escaping.
    hdrs = _build_conversion_headers(_HeaderSpec(original_url="https://münchen.de/path\r\n"))
    assert hdrs["X-Original-URL"] == "https://xn--mnchen-3ya.de/path"

    # `CORE-006` & `DLC-5`: proxy strips userinfo from Host, fails over across IPs, rejects port 0/>65535.
    head = _rewrite_http_request_head(
        "GET", "HTTP/1.1", urlsplit(f"http://{cred}@example.com:8080/x"), []
    )
    assert b"Host: example.com:8080" in head
    assert b"s3cr3tTok" not in head

    egress = MagicMock()
    egress.resolve_host = AsyncMock(return_value=["2001:db8::1", "93.184.216.34"])
    proxy = BrowserEgressProxy(egress_policy=egress)
    attempts: list[str] = []

    async def _open_conn(host: str, port: int):
        attempts.append(f"{host}:{port}")
        if host == "2001:db8::1":
            raise OSError("IPv6 unreachable")
        return MagicMock(), MagicMock()

    with patch("downloader.browser.egress_proxy.asyncio.open_connection", side_effect=_open_conn):
        await proxy._open_pinned_upstream("example.com", 80)
    assert attempts == ["2001:db8::1:80", "93.184.216.34:80"]

    with pytest.raises(URLValidationError):
        await proxy._forward_http(
            ("GET", "http://example.com:99999/", "HTTP/1.1"), [], AsyncMock(), MagicMock()
        )
    with pytest.raises(URLValidationError):
        await proxy._forward_http(
            ("GET", "http://example.com:0/", "HTTP/1.1"), [], AsyncMock(), MagicMock()
        )

    # `M0-01`: blog index and short article after `<main><header>` keep unlabeled `<article>` body.
    index_html = (
        b"<html><body><main><h1>Blog</h1>"
        b"<p>Intro paragraph longer than each card summary here.</p>"
        b"<article><h2>Post One</h2><p>Summary.</p></article></main></body></html>"
    )
    assert "Post One" in convert_content(index_html, "text/html", "markdown")
    short_art = (
        b"<html><body><main><header><h1>Headline</h1><p>By Alice on Monday morning</p></header>"
        b"<article><p>Short body.</p></article></main></body></html>"
    )
    short_md = convert_content(short_art, "text/html", "markdown")
    assert "Headline" in short_md and "Short body." in short_md

    # `DLS-5`: rate-limit storage error message redacts embedded Redis credentials.
    rl_mw = RateLimitMiddleware(FastAPI())
    with caplog.at_level(logging.WARNING, logger="downloader.ratelimit_middleware"):
        caplog.clear()
        rl_mw._get_strategy(
            Settings(ratelimit=RateLimitConfig(storage_uri=f"badscheme://{cred}@redis.local/0"))
        )
    assert "s3cr3tTok" not in caplog.text

    _ = main_app
