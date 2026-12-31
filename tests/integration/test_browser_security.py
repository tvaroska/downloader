"""Integration tests for browser security measures."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from downloader.browser.manager import BrowserConfig, BrowserPool
from downloader.validation import URLValidationError
from tests.conftest import validate_url_sync as validate_url


class TestFileURLBlocking:
    """Test that file:// URLs are blocked for security."""

    def test_file_url_blocked_etc_passwd(self):
        """Test that file:///etc/passwd is blocked."""
        with pytest.raises(URLValidationError) as exc_info:
            validate_url("file:///etc/passwd")

        assert "file://" in str(exc_info.value).lower()
        assert "not allowed" in str(exc_info.value).lower()

    def test_file_url_blocked_relative(self):
        """Test that relative file:// URLs are blocked."""
        with pytest.raises(URLValidationError) as exc_info:
            validate_url("file://./secret.txt")

        assert "file://" in str(exc_info.value).lower()

    def test_file_url_blocked_home_ssh(self):
        """Test that file:///home/user/.ssh/id_rsa is blocked."""
        with pytest.raises(URLValidationError) as exc_info:
            validate_url("file:///home/user/.ssh/id_rsa")

        assert "file://" in str(exc_info.value).lower()

    def test_file_url_blocked_windows(self):
        """Test that Windows-style file:// URLs are blocked."""
        with pytest.raises(URLValidationError) as exc_info:
            validate_url("file:///C:/Windows/System32/config/SAM")

        assert "file://" in str(exc_info.value).lower()

    def test_file_url_error_message_user_friendly(self):
        """Test that error message is clear and user-friendly."""
        with pytest.raises(URLValidationError) as exc_info:
            validate_url("file:///etc/passwd")

        error_msg = str(exc_info.value)
        # Should mention local file system access is not allowed
        assert "local file system" in error_msg.lower() or "file://" in error_msg.lower()
        assert "not allowed" in error_msg.lower()

    def test_http_url_allowed(self):
        """Test that http:// URLs pass validation."""
        # This should not raise - just validate the scheme is accepted
        # Note: may raise other validation errors (SSRF, etc) but not scheme error
        try:
            result = validate_url("http://example.com")
            assert result.startswith("http://")
        except URLValidationError as e:
            # If it raises, it should NOT be about scheme
            assert "file://" not in str(e).lower()
            assert "http" not in str(e).lower() or "https" in str(e).lower()

    def test_https_url_allowed(self):
        """Test that https:// URLs pass validation."""
        try:
            result = validate_url("https://example.com")
            assert result.startswith("https://")
        except URLValidationError as e:
            # If it raises, it should NOT be about scheme
            assert "file://" not in str(e).lower()


class TestMemoryLimitEnforcement:
    """Test browser memory limit configuration."""

    def test_default_memory_limit_512mb(self):
        """Test that default config has 512MB memory limit."""
        config = BrowserConfig()
        assert config.memory_limit_mb == 512

    def test_custom_memory_limit_256mb(self):
        """Test that custom memory limit is respected."""
        config = BrowserConfig(memory_limit_mb=256)
        assert config.memory_limit_mb == 256

    def test_custom_memory_limit_1024mb(self):
        """Test larger memory limit configuration."""
        config = BrowserConfig(memory_limit_mb=1024)
        assert config.memory_limit_mb == 1024

    def test_memory_flag_in_launch_args(self):
        """Test that --js-flags contains memory limit."""
        config = BrowserConfig(memory_limit_mb=512)
        args = config.get_launch_args()

        # Find the js-flags argument
        js_flags_arg = None
        for arg in args:
            if "--js-flags=" in arg:
                js_flags_arg = arg
                break

        assert js_flags_arg is not None
        assert "--js-flags=--max-old-space-size=512" in js_flags_arg

    def test_memory_flag_custom_value_in_launch_args(self):
        """Test custom memory limit appears correctly in launch args."""
        config = BrowserConfig(memory_limit_mb=768)
        args = config.get_launch_args()

        assert "--js-flags=--max-old-space-size=768" in args

    def test_webgl_disabled_in_launch_args(self):
        """Test that --disable-webgl is in launch args for security."""
        config = BrowserConfig()
        args = config.get_launch_args()

        assert "--disable-webgl" in args

    def test_security_flags_present(self):
        """Test that essential security flags are present."""
        config = BrowserConfig()
        args = config.get_launch_args()

        # These flags should be present for security
        assert "--no-sandbox" in args
        assert "--disable-extensions" in args
        assert "--disable-plugins" in args
        assert "--disable-remote-fonts" in args
        assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" in args
        assert "--enforce-webrtc-ip-permission-check" in args


@pytest.mark.asyncio
class TestProcessCleanup:
    """Test browser close timeout cleanup."""

    async def test_close_browser_graceful_success(self):
        """Test that browser closes gracefully within timeout."""
        config = BrowserConfig(close_timeout=5.0)
        pool = BrowserPool(config)

        mock_browser = MagicMock()
        mock_browser.is_connected.return_value = True
        mock_browser.close = AsyncMock()

        result = await pool._close_browser_with_timeout(mock_browser)

        assert result is True
        mock_browser.close.assert_called_once()

    async def test_close_browser_timeout_returns_false(self):
        """Test that timeout during close returns False."""
        config = BrowserConfig(close_timeout=0.1)
        pool = BrowserPool(config)

        mock_browser = MagicMock()
        mock_browser.is_connected.return_value = True

        # Simulate timeout during close
        async def slow_close():
            await asyncio.sleep(10)  # Will timeout

        mock_browser.close = slow_close

        result = await pool._close_browser_with_timeout(mock_browser)

        assert result is False

    async def test_close_browser_uses_configured_timeout(self):
        """Test that close uses configured timeout value."""
        config = BrowserConfig(close_timeout=10.0)
        pool = BrowserPool(config)

        mock_browser = MagicMock()
        mock_browser.is_connected.return_value = True
        mock_browser.close = AsyncMock()

        async def _run_immediately(coro, timeout=None):
            return await coro

        with patch(
            "downloader.browser.manager.asyncio.wait_for", side_effect=_run_immediately
        ) as mock_wait_for:
            await pool._close_browser_with_timeout(mock_browser)

            mock_wait_for.assert_called_once()
            call_args = mock_wait_for.call_args
            assert call_args[1]["timeout"] == 10.0

    async def test_pool_default_config_values(self):
        """Test BrowserPool has correct default config."""
        pool = BrowserPool()

        assert pool.config.pool_size == 3
        assert pool.config.memory_limit_mb == 512
        assert pool.config.acquire_timeout == 30.0
        assert pool.config.headless is True
        assert pool.config.close_timeout == 5.0

    async def test_pool_custom_config(self):
        """Test BrowserPool accepts custom config."""
        config = BrowserConfig(
            pool_size=5,
            memory_limit_mb=1024,
            close_timeout=10.0,
        )
        pool = BrowserPool(config)

        assert pool.config.pool_size == 5
        assert pool.config.memory_limit_mb == 1024
        assert pool.config.close_timeout == 10.0


def _resolve_headless_shell_executable() -> str | None:
    """Resolve Playwright headless-shell binary when default cache revision differs on host."""
    from pathlib import Path

    cache_root = Path.home() / ".cache" / "ms-playwright"
    if not cache_root.is_dir():
        return None
    candidates = sorted(
        cache_root.glob("chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell")
    )
    return str(candidates[-1]) if candidates else None


async def _probe_webrtc_stun_udp(launch_args: list[str]) -> bool:
    """Launch headless Chromium behind a blackhole HTTP proxy and check if STUN UDP leaks."""
    import socket

    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import ProxySettings, async_playwright

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.setblocking(False)
    port = sock.getsockname()[1]
    received_udp = False
    try:
        async with async_playwright() as pw:
            proxy_cfg = ProxySettings(server="http://127.0.0.1:9", bypass="example.invalid")
            try:
                browser = await pw.chromium.launch(
                    headless=True,
                    args=launch_args,
                    proxy=proxy_cfg,
                )
            except PlaywrightError:
                fallback_exe = _resolve_headless_shell_executable()
                if fallback_exe is None:
                    raise
                browser = await pw.chromium.launch(
                    executable_path=fallback_exe,
                    headless=True,
                    args=launch_args,
                    proxy=proxy_cfg,
                )

            try:
                ctx = await browser.new_context()
                page = await ctx.new_page()
                await page.set_content(
                    "<script>"
                    f"(async () => {{"
                    f"  const pc = new RTCPeerConnection({{iceServers: [{{urls: 'stun:127.0.0.1:{port}'}}]}});"
                    f"  pc.createDataChannel('probe');"
                    f"  const offer = await pc.createOffer();"
                    f"  await pc.setLocalDescription(offer);"
                    f"}})();"
                    "</script>"
                )
                for _ in range(25):
                    try:
                        payload, _ = sock.recvfrom(4096)
                        if payload:
                            received_udp = True
                            break
                    except BlockingIOError:
                        await asyncio.sleep(0.05)
                await ctx.close()
            finally:
                await browser.close()
    finally:
        sock.close()
    return received_udp


@pytest.mark.integration
@pytest.mark.requires_playwright
class TestWebRTCUDPEgressGuard:
    """Real-Chromium verification that `BrowserConfig` blocks non-proxied WebRTC UDP (`S-4`)."""

    @pytest.mark.asyncio
    async def test_webrtc_stun_udp_blocked_by_browser_launch_policy(self) -> None:
        hardened_args = BrowserConfig().get_launch_args()
        unprotected_args = [arg for arg in hardened_args if "webrtc" not in arg.lower()]

        # Positive control: without the WebRTC IP-handling flag, Chromium sends STUN UDP outside proxy.
        assert await _probe_webrtc_stun_udp(unprotected_args) is True
        # Hardened BrowserConfig blocks non-proxied WebRTC UDP completely.
        assert await _probe_webrtc_stun_udp(hardened_args) is False
