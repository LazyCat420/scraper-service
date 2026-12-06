"""Tests for scraper_main fail-closed API key authentication."""

from __future__ import annotations

import secrets
import sys
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
import pytest

_ROOT = Path(__file__).resolve().parents[1]
_TRADING_SVC = _ROOT.parents[1] / "finance" / "trading" / "trading-service"
if not _TRADING_SVC.is_dir():
    # When running inside .worktrees/wt-<topic>
    _TRADING_SVC = _ROOT.parents[3] / "finance" / "trading" / "trading-service"
for _p in (str(_ROOT), str(_TRADING_SVC)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import scraper_main  # noqa: E402


def _make_client() -> TestClient:
    app = FastAPI()

    @app.get("/guarded", dependencies=[Depends(scraper_main.require_api_key)])
    async def guarded() -> dict[str, bool]:
        return {"ok": True}

    return TestClient(app)


def test_unset_key_fails_closed_with_503_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scraper_main, "SCRAPER_API_KEY", "")
    monkeypatch.delenv("SCRAPER_ALLOW_UNAUTHENTICATED", raising=False)
    resp = _make_client().get("/guarded")
    assert resp.status_code == 503


@pytest.mark.parametrize("flag", ["1", "true", "TRUE"])
def test_unset_key_allows_only_with_explicit_opt_out(
    monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    monkeypatch.setattr(scraper_main, "SCRAPER_API_KEY", "")
    monkeypatch.setenv("SCRAPER_ALLOW_UNAUTHENTICATED", flag)
    resp = _make_client().get("/guarded")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


def test_unset_key_rejects_falsy_opt_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scraper_main, "SCRAPER_API_KEY", "")
    monkeypatch.setenv("SCRAPER_ALLOW_UNAUTHENTICATED", "0")
    assert _make_client().get("/guarded").status_code == 503


def test_configured_key_always_enforced_even_with_opt_out(monkeypatch: pytest.MonkeyPatch) -> None:
    token = secrets.token_hex(16)
    monkeypatch.setattr(scraper_main, "SCRAPER_API_KEY", token)
    monkeypatch.setenv("SCRAPER_ALLOW_UNAUTHENTICATED", "1")
    client = _make_client()
    assert client.get("/guarded").status_code == 401
    assert client.get("/guarded", headers={"x-scraper-key": "wrong"}).status_code == 401
    # Non-ASCII raw latin-1 header bytes must return 401 (never TypeError -> 500)
    assert client.get("/guarded", headers=[(b"x-scraper-key", b"caf\xe9")]).status_code == 401
    ok = client.get("/guarded", headers={"x-scraper-key": token})
    assert ok.status_code == 200
    assert ok.json() == {"ok": True}
