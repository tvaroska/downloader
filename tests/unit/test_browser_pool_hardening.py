"""BrowserPool hardening tests for `DLC-2`, `DLC-6`, and `DLC-9` (`M1`)."""

from __future__ import annotations

import asyncio
import signal
from contextlib import suppress
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from playwright.async_api import Browser

from downloader.browser.manager import BrowserConfig, BrowserPool


@pytest.mark.unit
async def test_launch_browser_pins_loopback_proxy_bypass() -> None:
    """`M1`/`DLC-9`: Active `BrowserEgressProxy` sets `proxy['bypass'] == '<-loopback>'`."""
    pool = BrowserPool(BrowserConfig(pool_size=1))
    mock_pw = MagicMock()
    mock_pw.chromium.launch = AsyncMock(return_value=MagicMock(spec=Browser))
    pool._playwright = mock_pw
    pool._egress_proxy = MagicMock(port=41234, server_url="http://127.0.0.1:41234")

    await pool._launch_browser()

    assert mock_pw.chromium.launch.await_args is not None
    kwargs = mock_pw.chromium.launch.await_args.kwargs
    assert kwargs["proxy"] == {
        "server": "http://127.0.0.1:41234",
        "bypass": "<-loopback>",
    }


@pytest.mark.unit
async def test_replace_browser_reserves_capacity_through_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`DLC-2`/`M0-06`: Tracked + reserved slots stay `<= pool_size` across cancelled recycling."""

    def _make_browser() -> MagicMock:
        br = MagicMock(spec=Browser)
        br.is_connected.return_value = True
        br.close = AsyncMock()
        return br

    pool = BrowserPool(BrowserConfig(pool_size=1, max_uses_per_browser=1, acquire_timeout=1.0))
    closing = asyncio.Event()
    resume_close = asyncio.Event()
    old_browser = _make_browser()
    replacement = _make_browser()
    closed: list[object] = []

    async def _fake_close(browser: object, **_kwargs: object) -> bool:
        closed.append(browser)
        if browser is old_browser:
            closing.set()
            await resume_close.wait()
        return True

    monkeypatch.setattr(pool, "_close_browser_with_timeout", _fake_close)
    launch_mock = AsyncMock(return_value=replacement)
    monkeypatch.setattr(pool, "_launch_browser", launch_mock)
    pool._all_browsers.add(old_browser)
    pool._browser_health[old_browser] = {"usage_count": 1, "healthy": True, "pid": None}

    releasing = asyncio.create_task(pool.release_browser(old_browser))
    await asyncio.wait_for(closing.wait(), timeout=1.0)
    releasing.cancel()
    with suppress(asyncio.CancelledError):
        await releasing

    # While old_browser is still closing, the slot stays reserved so get_browser cannot launch a 2nd browser.
    assert pool.active_browser_count == 0
    assert pool.reserved_slot_count == 1
    assert pool.active_browser_count + pool.reserved_slot_count <= pool.pool_size

    acquire_task = asyncio.create_task(pool.get_browser())
    await asyncio.sleep(0.02)
    assert not acquire_task.done()
    assert launch_mock.await_count == 0

    resume_close.set()
    acquired = await asyncio.wait_for(acquire_task, timeout=1.0)
    assert acquired is replacement
    assert pool.active_browser_count == 1
    assert pool.reserved_slot_count == 0
    assert launch_mock.await_count == 1


@pytest.mark.unit
async def test_replace_browser_closes_surplus_without_blocking_and_keeps_pid_before_pop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`DLC-2`/`DLC-6`: Reads PID before popping `_browser_health` and closes surplus instead of blocking."""
    pool = BrowserPool(BrowserConfig(pool_size=1, close_timeout=0.02))
    old_browser = MagicMock(spec=Browser)
    old_browser.is_connected.return_value = True

    async def _hang() -> None:
        await asyncio.sleep(5.0)

    old_browser.close = _hang
    pool._all_browsers.add(old_browser)
    pool._browser_health[old_browser] = {"usage_count": 5, "healthy": False, "pid": 515151}

    surplus = MagicMock(spec=Browser)
    surplus.is_connected.return_value = True
    surplus.close = AsyncMock()
    other = MagicMock(spec=Browser)
    other.is_connected.return_value = True

    async def _launch_when_full() -> Browser:
        pool._all_browsers.add(other)
        pool._available_browsers.put_nowait(other)
        return surplus

    monkeypatch.setattr(pool, "_launch_browser", _launch_when_full)
    with patch("downloader.browser.manager.os.kill") as mock_kill:
        await asyncio.wait_for(pool._replace_browser(old_browser), timeout=1.0)

    mock_kill.assert_called_once_with(515151, signal.SIGKILL)
    surplus.close.assert_awaited_once()
    assert pool.active_browser_count == 1
    assert pool.reserved_slot_count == 0


@pytest.mark.unit
async def test_spec_browser_timeout_disposes_playwright_connection_and_restarts() -> None:
    """`DLC-6`: Real Playwright `Browser` (no `.pid`) triggers `_impl_obj._connection.stop_async()`."""
    pool = BrowserPool(BrowserConfig(pool_size=1, close_timeout=0.02))
    pool._playwright = MagicMock()
    hung = MagicMock(spec=Browser)
    assert not hasattr(hung, "pid")
    assert not hasattr(hung, "process")
    hung.is_connected.return_value = True

    async def _hang() -> None:
        await asyncio.sleep(5.0)

    hung.close = _hang
    conn = MagicMock()
    conn.stop_async = AsyncMock()
    impl = MagicMock(_connection=conn, _should_close_connection_on_close=True)
    hung._impl_obj = impl

    result = await pool._close_browser_with_timeout(hung)
    assert result is False
    conn.stop_async.assert_awaited_once()
    assert pool._playwright is None
    assert pool._playwright_reset_needed is True


@pytest.mark.unit
async def test_teardown_skips_connection_stop_while_sibling_slot_reserved() -> None:
    """Active sibling launch reservation prevents stopping the shared Playwright connection."""
    pool = BrowserPool(BrowserConfig(pool_size=2, close_timeout=0.02))
    pw = MagicMock()
    pool._playwright = pw
    pool._reserved_slots = 1
    hung = MagicMock(spec=Browser)
    hung.is_connected.return_value = True

    async def _hang() -> None:
        await asyncio.sleep(5.0)

    hung.close = _hang
    conn = MagicMock(stop_async=AsyncMock())
    hung._impl_obj = MagicMock(_connection=conn, _should_close_connection_on_close=False)

    assert await pool._close_browser_with_timeout(hung, self_reserved=0) is False
    conn.stop_async.assert_not_awaited()
    assert pool._playwright is pw


@pytest.mark.unit
async def test_replenish_cancel_while_waiting_on_lock_releases_slot_and_closes_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling `_replenish_browser_if_needed` before lock re-acquire leaks neither slot nor browser."""
    pool = BrowserPool(BrowserConfig(pool_size=1))
    launched = asyncio.Event()
    release_launch = asyncio.Event()
    new_browser = MagicMock(spec=Browser)
    new_browser.is_connected.return_value = True
    new_browser.close = AsyncMock()

    async def _launch() -> Browser:
        launched.set()
        await release_launch.wait()
        return new_browser

    monkeypatch.setattr(pool, "_launch_browser", _launch)
    task = asyncio.create_task(pool._replenish_browser_if_needed())
    await asyncio.wait_for(launched.wait(), timeout=1.0)
    async with pool._lock:
        release_launch.set()
        await asyncio.sleep(0)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    assert pool.reserved_slot_count == 0
    assert pool.active_browser_count == 0
    new_browser.close.assert_awaited_once()
