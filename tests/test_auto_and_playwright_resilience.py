"""Deterministic offline resilience tests for AutoEngine and PlaywrightEngine."""

from __future__ import annotations

import asyncio
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_TRADING_SVC = _ROOT.parents[1] / "finance" / "trading" / "trading-service"
if not _TRADING_SVC.is_dir():
    # When running inside .worktrees/wt-<topic>
    _TRADING_SVC = _ROOT.parents[3] / "finance" / "trading" / "trading-service"
for _p in (str(_ROOT), str(_TRADING_SVC)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app.scraper.core import (  # noqa: E402
    content_quality, metrics as metrics_mod, url_guard as url_guard_mod,
)
from app.scraper.core.base_result import ScrapeResult  # noqa: E402
from app.scraper.core.failure_cache import FailureCache, SqliteFailureStore  # noqa: E402
from app.scraper.core.shared_limiter import SharedRateLimiter  # noqa: E402
from app.scraper.engines import auto_engine as auto_mod, playwright_engine as pw_mod  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FailureCache:
    cache = FailureCache(store=SqliteFailureStore(str(tmp_path / "failure_cache.db")))
    monkeypatch.setattr(auto_mod, "failure_cache", cache)
    monkeypatch.setattr(metrics_mod, "_STORE", metrics_mod.MetricsStore(str(tmp_path / "metrics.db")))
    monkeypatch.setattr(pw_mod, "rate_limiter", SharedRateLimiter(default_rate=1000.0, db_path=str(tmp_path / "rate.db")))
    monkeypatch.setattr(pw_mod, "_browser_semaphore", None)
    monkeypatch.setattr(
        url_guard_mod.socket, "getaddrinfo",
        lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
    )
    return cache


def _http_res(url: str, *, status_code: int | None, engine_used: str = "http",
              content: str | None = "Access Denied", error: str = "HTTP error",
              counted: bool = False) -> ScrapeResult:
    return ScrapeResult(
        url=url, success=False, content=content, data={}, error=error,
        engine_used=engine_used, scraped_at=datetime.now(timezone.utc),
        status_code=status_code, _counted=counted,
    )


def _install_fake_playwright(
    monkeypatch: pytest.MonkeyPatch, *, status: int | None = 200,
    body: str | None = None, launch_exc: Exception | None = None,
    goto_exc: Exception | None = None, final_url: str = "https://blocked.example/article",
):
    cdp = SimpleNamespace(on=lambda *a, **kw: None, send=AsyncMock())
    locator = SimpleNamespace(count=AsyncMock(return_value=0))
    page = SimpleNamespace(
        url=final_url, route=AsyncMock(),
        goto=AsyncMock(side_effect=goto_exc, return_value=SimpleNamespace(status=status)),
        mouse=SimpleNamespace(move=AsyncMock()), wait_for_timeout=AsyncMock(),
        locator=lambda _sel: locator, evaluate=AsyncMock(return_value=body),
    )
    context = SimpleNamespace(new_page=AsyncMock(return_value=page), new_cdp_session=AsyncMock(return_value=cdp))
    browser = SimpleNamespace(new_context=AsyncMock(return_value=context), close=AsyncMock())

    class _FakeCtx:
        async def __aenter__(self):
            return SimpleNamespace(chromium=SimpleNamespace(launch=AsyncMock(side_effect=launch_exc, return_value=browser)))

        async def __aexit__(self, *a):
            return False

    fake_api = SimpleNamespace(async_playwright=lambda: _FakeCtx())
    monkeypatch.setitem(sys.modules, "playwright", SimpleNamespace(async_api=fake_api))
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_api)
    monkeypatch.setitem(sys.modules, "playwright_stealth", None)
    return browser


@pytest.mark.parametrize(("content", "status_code", "expected"), [
    (None, 200, False),
    ("too short " * 5, 200, False),
    ("Valid article prose " * 20, 403, False),
    ("Access Denied. " + ("Cloudflare cf-browser-verification challenge " * 5), 200, False),
    ("Access Denied. You don't have permission to access this server. " * 5, 403, False),
    ("Earnings beat consensus as revenue climbed 18% year over year. " * 5, 200, True),
])
def test_playwright_is_usable_result_rejects_bot_walls_and_4xx(
    content: str | None, status_code: int | None, expected: bool
) -> None:
    assert pw_mod._is_usable_result(content, status_code) is expected


@pytest.mark.parametrize(("pw_status", "pw_body"), [
    (403, "Access Denied. You don't have permission on this server. " * 5),
    (200, "Just a moment while we check your browser via Cloudflare cf-browser-verification. " * 3),
])
def test_auto_engine_rejects_playwright_block_wall_without_double_counting(
    monkeypatch: pytest.MonkeyPatch, _isolated_state: FailureCache, pw_status: int, pw_body: str
) -> None:
    url = "https://blocked.example/article"
    _install_fake_playwright(monkeypatch, status=pw_status, body=pw_body, final_url=url)
    engine = auto_mod.AutoEngine()
    engine.http_engine.fetch = AsyncMock(return_value=_http_res(url, status_code=403, error="HTTP 403"))

    res = asyncio.run(engine.fetch(url, {}))
    counters = metrics_mod.get_engine_counters()
    assert (res.success, res.engine_used, res.status_code) == (False, "auto (failed)", pw_status)
    assert counters["playwright"]["failure"] == 1 and counters["playwright"]["success"] == 0
    assert counters["auto"]["failure"] == 1 and counters["http"]["failure"] == 1
    assert _isolated_state.check(url) is None
    assert _isolated_state.store.browser_history("blocked.example")[:2] == (1, 0)


def test_auto_engine_skips_playwright_when_domain_browser_hopeless(_isolated_state: FailureCache) -> None:
    for _ in range(content_quality.SKIP_AFTER_THIN):
        _isolated_state.record_browser_result("hopeless.example", False)
    url = "https://hopeless.example/news/1"
    engine = auto_mod.AutoEngine()
    engine.http_engine.fetch = AsyncMock(return_value=_http_res(url, status_code=403, error="HTTP 403"))
    engine.playwright_engine.fetch = AsyncMock()

    res = asyncio.run(engine.fetch(url, {}))
    counters = metrics_mod.get_engine_counters()
    assert (res.success, res.engine_used, res.status_code) == (False, "auto (skipped)", 403)
    assert "browser yields no usable page" in (res.error or "")
    engine.playwright_engine.fetch.assert_not_awaited()
    assert counters["auto"]["skipped"] == 1 and counters["auto"]["failure"] == 0
    assert counters["skip_reasons"]["browser_hopeless"] == 1
    assert counters["playwright"]["failure"] == 0


@pytest.mark.parametrize("status_code", [429, 503, None])
def test_auto_engine_waiting_status_never_escalates_or_poisons_cache(
    _isolated_state: FailureCache, status_code: int | None
) -> None:
    url = "https://paced.example/story"
    engine = auto_mod.AutoEngine()
    engine.http_engine.fetch = AsyncMock(
        return_value=_http_res(url, status_code=status_code, engine_used="http (waiting)",
                               content=None, error="site asked us to wait 60 s", counted=True)
    )
    engine.playwright_engine.fetch = AsyncMock()

    res = asyncio.run(engine.fetch(url, {}))
    counters = metrics_mod.get_engine_counters()
    assert (res.success, res.engine_used, res.status_code) == (False, "auto (waiting)", status_code)
    engine.playwright_engine.fetch.assert_not_awaited()
    assert _isolated_state.check(url) is None and _isolated_state.store.browser_history("paced.example") is None
    assert counters["http"]["fallback"] == 0 and counters["auto"]["fallback"] == 0
    assert counters["auto"]["failure"] == 1


def test_playwright_missing_dependency_fails_gracefully(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "playwright.async_api", None)
    res = asyncio.run(pw_mod.PlaywrightEngine().fetch("https://example.com/news", {}))
    assert (res.success, res.content, res.engine_used, res._counted) == (False, None, "playwright", True)
    assert "playwright not installed" in (res.error or "")
    assert metrics_mod.get_engine_counters()["playwright"]["failure"] == 1


@pytest.mark.parametrize(("exc_kwargs", "expect_close"), [
    ({"launch_exc": TimeoutError("BrowserType.launch: Timeout 30000ms exceeded")}, False),
    ({"goto_exc": asyncio.TimeoutError("Page.goto: Timeout 20000ms exceeded")}, True),
])
def test_playwright_launch_or_nav_timeout_fails_gracefully(
    monkeypatch: pytest.MonkeyPatch, exc_kwargs: dict[str, Exception], expect_close: bool
) -> None:
    browser = _install_fake_playwright(monkeypatch, final_url="https://example.com/a", **exc_kwargs)
    res = asyncio.run(pw_mod.PlaywrightEngine().fetch("https://example.com/a", {}))
    assert (res.success, res.content, res.engine_used, res._counted) == (False, None, "playwright", True)
    assert "Timeout" in (res.error or "")
    assert metrics_mod.get_engine_counters()["playwright"]["failure"] == 1
    (browser.close.assert_awaited_once if expect_close else browser.close.assert_not_awaited)()
