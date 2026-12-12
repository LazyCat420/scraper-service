"""YouTube search publication-window (era slice) tests — no network.

The collector filters yt-dlp's approximate upload dates client-side, so these
tests stub the yt-dlp search layer and exercise the real filtering path.
"""

import asyncio
import json

import pytest
from pydantic import ValidationError

from app.scraper.api.schemas import CollectRequest
from app.scraper.collectors import youtube_collector as yt


VIDEOS = [
    {"id": "v2008", "title": "2008 video", "channel": "c", "upload_date": "20080615"},
    {"id": "v2014", "title": "2014 video", "channel": "c", "upload_date": "20140615"},
    {"id": "v2021", "title": "2021 video", "channel": "c", "upload_date": "20210601"},
    {"id": "vundated", "title": "no date", "channel": "c"},
]


@pytest.fixture(autouse=True)
def _clean_cache():
    yt._SEARCH_CACHE.clear()
    yt._SEARCH_CACHE_STATS["hits"] = 0
    yt._SEARCH_CACHE_STATS["misses"] = 0
    yield
    yt._SEARCH_CACHE.clear()


@pytest.fixture
def fake_search(monkeypatch):
    """Stub the yt-dlp search and record the fetch count it was asked for."""
    calls = []

    def _fake(self, query, max_results, sort=None, sp=None, range_key=""):
        calls.append({"max_results": max_results, "range_key": range_key})
        return [dict(v) for v in VIDEOS]

    monkeypatch.setattr(yt.YouTubeCollector, "_search_youtube", _fake)
    return calls


def _search(**kwargs):
    kwargs.setdefault("max_results", 10)
    return asyncio.run(
        yt.YouTubeCollector().search(
            query="garden",
            days_back=0,
            require_transcript=False,
            **kwargs,
        )
    )


def _ids(videos):
    return [v.video_id for v in videos]


def test_before_bound_keeps_older_and_drops_expected(fake_search):
    videos = _search(published_before="20141231")

    assert _ids(videos) == ["v2008", "v2014"]
    # Ordering from the raw yt-dlp list is preserved (relevance order).
    assert "vundated" not in _ids(videos)
    assert "v2021" not in _ids(videos)


def test_after_bound_keeps_newer(fake_search):
    videos = _search(published_after="20100101")

    assert _ids(videos) == ["v2014", "v2021"]
    assert "vundated" not in _ids(videos)


def test_both_bounds_combine(fake_search):
    videos = _search(published_after="20100101", published_before="20141231")

    assert _ids(videos) == ["v2014"]


def test_unbounded_search_filters_nothing(fake_search):
    videos = _search()

    assert _ids(videos) == ["v2008", "v2014", "v2021", "vundated"]
    # Unbounded requests ask yt-dlp for exactly offset + max_results.
    assert fake_search[0]["max_results"] == 10
    assert fake_search[0]["range_key"] == ""


def test_bounded_search_overfetches(fake_search):
    asyncio.run(
        yt.YouTubeCollector().search(
            query="garden",
            max_results=2,
            days_back=0,
            require_transcript=False,
            published_before="20141231",
        )
    )

    # min(300, max(2, 2 * 5)) = 10 raw entries requested so the filter can
    # still fill max_results.
    assert fake_search[0]["max_results"] == 10
    assert fake_search[0]["range_key"] == "-20141231"


def test_bounded_overfetch_caps_at_300(fake_search):
    asyncio.run(
        yt.YouTubeCollector().search(
            query="garden",
            max_results=100,
            days_back=0,
            require_transcript=False,
            published_after="20100101",
        )
    )

    assert fake_search[0]["max_results"] == 300
    assert fake_search[0]["range_key"] == "20100101-"


def test_window_slices_to_max_results_after_filtering(fake_search):
    videos = _search(published_before="20141231", max_results=1)

    assert _ids(videos) == ["v2008"]


def test_invalid_direct_bound_is_ignored_with_warning(fake_search, caplog):
    videos = _search(published_before="2015-03-31")

    assert _ids(videos) == ["v2008", "v2014", "v2021", "vundated"]
    assert fake_search[0]["range_key"] == ""
    assert "invalid published_before" in caplog.text.lower()


def test_collect_request_accepts_compact_dates():
    req = CollectRequest(
        source="youtube",
        query="ambient",
        published_after="20100101",
        published_before="20151231",
    )

    assert req.published_after == "20100101"
    assert req.published_before == "20151231"


@pytest.mark.parametrize(
    "bad_value",
    ["2015", "2015-03-31", "201503aa", "20151332", 20150331],
)
def test_collect_request_rejects_non_yyyymmdd(bad_value):
    with pytest.raises(ValidationError):
        CollectRequest(source="youtube", query="ambient", published_before=bad_value)


def test_collect_request_extra_ignore_still_holds():
    req = CollectRequest(source="youtube", query="ambient", some_future_field=1)

    assert not hasattr(req, "some_future_field")


def test_cache_key_includes_window(monkeypatch):
    """A bounded call must never share a cache entry with an unbounded one."""

    class FakeResult:
        returncode = 0
        stdout = json.dumps({"id": "cached", "title": "t"}) + "\n"
        stderr = ""

    monkeypatch.setattr(yt.subprocess, "run", lambda *a, **k: FakeResult())

    collector = yt.YouTubeCollector()
    unbounded = collector._search_youtube("garden", 5)
    bounded_a = collector._search_youtube("garden", 5, range_key="20100101-20141231")
    bounded_b = collector._search_youtube("garden", 5, range_key="20150101-")

    assert unbounded == bounded_a == bounded_b
    keys = {key for key in yt._SEARCH_CACHE}
    assert len(keys) == 3
    assert len({key[2] for key in keys}) == 3
    assert yt._SEARCH_CACHE_STATS["misses"] == 3
    assert yt._SEARCH_CACHE_STATS["hits"] == 0

    # Repeating a bounded call hits its own entry, not the unbounded one.
    assert collector._search_youtube("garden", 5, range_key="20100101-20141231")
    assert yt._SEARCH_CACHE_STATS["hits"] == 1
    assert len(yt._SEARCH_CACHE) == 3
