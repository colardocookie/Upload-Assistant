# ruff: noqa: S101
"""TMDb title searches cache responses, including misses, without caching a selection."""

import asyncio
from unittest.mock import AsyncMock, call

import httpx
import pytest

from src import metadata_cache, tmdb


@pytest.fixture
def search(tmp_path, monkeypatch):
    requests = []
    client = httpx.AsyncClient
    settings = {"metadata_cache_dir": "cache"}
    monkeypatch.setattr(tmdb, "default_config", settings)
    monkeypatch.setattr(tmdb, "tmdb_api_key", "test-key")
    monkeypatch.setattr(tmdb.asyncio, "sleep", AsyncMock())

    def respond(request):
        params = request.url.params
        requests.append((request.url.path, params["query"], params.get("year") or params.get("first_air_date_year")))
        rows = [{"id": 661, "name": "Example", "first_air_date": "2025-02-03"}] if request.url.path.endswith("/tv") else []
        return httpx.Response(200, json={"results": rows})

    monkeypatch.setattr(tmdb.httpx, "AsyncClient", lambda: client(transport=httpx.MockTransport(respond)))

    async def lookup(attempted=0):
        return await tmdb.get_tmdb_id("Example", 2025, "MOVIE", attempted=attempted, unattended=True, base_dir=str(tmp_path))

    return lookup, requests, settings


@pytest.mark.asyncio
async def test_repeated_search_replays_fallback_without_http_or_retry_sleep(search, tmp_path):
    lookup, requests, _ = search
    expected = (661, "TV")
    assert await lookup() == expected
    assert requests == [("/3/search/movie", "Example", "2025"), ("/3/search/movie", "Example", "2026"), ("/3/search/tv", "Example", "2025")]
    assert asyncio.sleep.await_args_list == [call(1), call(1)]

    metadata_cache.clear_memory_cache()
    requests.clear()
    asyncio.sleep.reset_mock()
    assert await lookup() == expected
    assert await lookup(attempted=1) == expected
    assert not requests
    asyncio.sleep.assert_not_awaited()
    entries = list((tmp_path / "cache").rglob("*.json"))
    assert len(entries) == 3
    assert all("test-key" not in entry.read_text() for entry in entries)


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", [{"metadata_cache_enabled": False}, {"metadata_cache_services": {"tmdb": {"enabled": False}}}])
async def test_cache_bypass_keeps_live_retry_pacing(search, setting):
    lookup, requests, settings = search
    settings.update(setting)
    assert await lookup() == await lookup() == (661, "TV")
    assert len(requests) == 6
    assert asyncio.sleep.await_args_list == [call(1)] * 4


@pytest.mark.asyncio
async def test_zero_negative_ttl_only_reuses_positive_result(search):
    lookup, requests, settings = search
    settings["metadata_cache_negative_ttl_minutes"] = 0
    assert await lookup() == (661, "TV")
    requests.clear()
    asyncio.sleep.reset_mock()
    assert await lookup() == (661, "TV")
    assert len(requests) == 2
    asyncio.sleep.assert_awaited_once_with(1)


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "body"), [(503, {"results": []}), (200, {}), (200, {"results": "bad"}), (200, {"results": [{}]}), (200, {"results": [{"id": "invalid"}]})])
async def test_invalid_response_does_not_poison_the_next_lookup(tmp_path, monkeypatch, status, body):
    responses = iter([httpx.Response(status, json=body), httpx.Response(200, json={"results": [{"id": 55}]})])
    client = httpx.AsyncClient
    monkeypatch.setattr(tmdb.httpx, "AsyncClient", lambda: client(transport=httpx.MockTransport(lambda _: next(responses))))
    cache = metadata_cache.cache_for(tmp_path, {"DEFAULT": {"metadata_cache_dir": "cache"}})

    with pytest.raises((ValueError, httpx.HTTPStatusError)):
        await tmdb._search_title_results("Example", None, "MOVIE", cache, retry=False)
    assert await tmdb._search_title_results("Example", None, "MOVIE", cache, retry=False) == [{"id": 55}]


@pytest.mark.asyncio
async def test_prompt_repeated_for_ambiguous_cached_results(tmp_path, monkeypatch):
    rows = [{"id": number, "title": "Example", "release_date": "2025-02-03"} for number in (661, 662)]
    client = httpx.AsyncClient
    respond = AsyncMock(return_value=httpx.Response(200, json={"results": rows}))
    monkeypatch.setattr(tmdb.httpx, "AsyncClient", lambda: client(transport=httpx.MockTransport(respond)))
    monkeypatch.setattr(tmdb, "default_config", {"metadata_cache_dir": "cache"})
    prompt = AsyncMock(side_effect=["1", "2"])
    monkeypatch.setattr(tmdb, "prompt_in_thread", prompt)

    assert await tmdb.get_tmdb_id("Example", 2025, "MOVIE", base_dir=str(tmp_path)) == (661, "MOVIE")
    assert await tmdb.get_tmdb_id("Example", 2025, "MOVIE", base_dir=str(tmp_path)) == (662, "MOVIE")
    respond.assert_awaited_once()
    assert prompt.await_count == 2
