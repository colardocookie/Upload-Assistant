# ruff: noqa: S101
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src import prep_helpers, tmdb
from src.meta import Meta

pytestmark = pytest.mark.asyncio


@pytest.fixture
def movie(tmp_path, monkeypatch):
    config = {"DEFAULT": {"metadata_cache_enabled": False}}
    monkeypatch.setattr(tmdb, "_apply_config", lambda _config: None)
    monkeypatch.setattr(tmdb, "default_config", config["DEFAULT"])
    manager = tmdb.TmdbManager(config)
    prep = SimpleNamespace(config=config, tmdb_manager=manager)
    meta = Meta(category="MOVIE", year=2024, base_dir=str(tmp_path), skip_trackers=True, unattended=True, uuid="Example.2024.mkv")
    state = SimpleNamespace(
        meta=meta,
        manager=manager,
        main={"title": "Example", "release_date": "2024-03-10", "overview": "A movie", "genres": [], "imdb_id": "tt1234567"},
        external={"imdb_id": "tt1234567"},
        requests=[],
        external_status=200,
        started=asyncio.Event(),
        finished=asyncio.Event(),
        release=asyncio.Event(),
        imdb_id=7654321,
    )

    async def search(*_args, quickie, **_kwargs):
        assert quickie
        state.started.set()
        try:
            await state.release.wait()
            return state.imdb_id
        finally:
            state.finished.set()

    async def details(imdb_id, **_kwargs):
        return {"imdbID": str(imdb_id), "title": "Example", "year": 2024, "type": "movie"}

    async def get(_client, url, **_kwargs):
        state.requests.append(url)
        if url.endswith("/search/movie"):
            await state.started.wait()
            body = {"results": [{"id": 42, "release_date": "2024-03-10"}]}
        elif url.endswith("/movie/42"):
            body = state.main
        elif url.endswith("/external_ids"):
            if isinstance(state.external, Exception):
                raise state.external
            body = state.external
        else:
            body = {}
        status = state.external_status if url.endswith("/external_ids") else 200
        return httpx.Response(status, json=body, request=httpx.Request("GET", url))

    async def run():
        async with asyncio.timeout(3):
            await prep_helpers.search_metadata(
                prep, meta, "Example", meta.uuid, meta.uuid, "Example", "Example", False, False, True, SimpleNamespace(), {}, {"media": {"track": [{}]}}
            )

    state.run = run
    monkeypatch.setattr(tmdb.httpx.AsyncClient, "get", get)
    monkeypatch.setattr(prep_helpers.imdb_manager, "search_imdb", search)
    monkeypatch.setattr(prep_helpers.imdb_manager, "get_imdb_info_api", details)
    return state


async def test_embedded_truenas_links_finish_without_waiting_for_imdb_retries(movie):
    movie.main.update(external_ids=movie.external, videos={"results": []}, credits={"cast": [], "crew": []}, keywords={"keywords": []})
    await movie.run()

    assert movie.finished.is_set() and not movie.release.is_set()
    assert (movie.meta.tmdb_id, movie.meta.imdb_id) == (42, 1234567)
    assert len(movie.requests) == 2


async def test_agreeing_movie_links_finish_without_waiting_for_imdb_retries(movie):
    await movie.run()

    assert movie.finished.is_set() and not movie.release.is_set()
    assert (movie.meta.tmdb_id, movie.meta.imdb_id, movie.meta.imdb_info["imdbID"]) == (42, 1234567, "1234567")
    assert len(movie.requests) == len(set(movie.requests))
    assert any(url.endswith("/external_ids") for url in movie.requests)


@pytest.mark.parametrize(
    ("main", "external", "expected"),
    [
        (None, {}, 7654321),
        ("tt1234567", {}, 1234567),
        ("tt1234567", httpx.ConnectError("offline"), 1234567),
        ("tt1234567", {"imdb_id": "tt7654321"}, 1234567),
        ("tt1234567", {"imdb_id": "tt5555555"}, 5555555),
    ],
)
async def test_missing_or_conflicting_movie_links_keep_quick_search_and_mismatch_rules(movie, main, external, expected, monkeypatch):
    movie.main["imdb_id"] = main
    movie.external = external
    check = tmdb._confirmed_movie_link

    def release_imdb(*args):
        movie.release.set()
        return check(*args)

    monkeypatch.setattr(tmdb, "_confirmed_movie_link", release_imdb)
    await movie.run()

    assert movie.finished.is_set() and movie.release.is_set()
    assert movie.meta.imdb_id == expected
    assert movie.meta.imdb_mismatch == (expected != movie.imdb_id)


async def test_imdb_completed_before_details_keeps_mismatch_handling(movie):
    movie.release.set()
    await movie.run()

    assert movie.meta.imdb_mismatch
    assert movie.meta.imdb_id == movie.meta.mismatched_imdb_id == 1234567


@pytest.mark.parametrize("error", [RuntimeError("failed"), asyncio.CancelledError()])
async def test_tmdb_failure_or_cancel_drains_imdb(movie, error, monkeypatch):
    monkeypatch.setattr(movie.manager, "set_tmdb_metadata", AsyncMock(side_effect=error))
    with pytest.raises(type(error)):
        await movie.run()

    assert movie.finished.is_set()


async def test_cancelling_prep_during_tmdb_title_search_drains_imdb(movie, monkeypatch):
    async def wait_for_title(*_args, **_kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(movie.manager, "get_tmdb_id", wait_for_title)
    task = asyncio.create_task(movie.run())
    await asyncio.wait_for(movie.started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert movie.finished.is_set()


@pytest.mark.parametrize(
    "overrides", [{"category": "TV"}, {"anime": True}, {"uuid": "SubsPlease"}, {"tvdb_id": 9}, {"tvdb_series_name": "Foo"}, {"mal_id": 99}, {"edit": True}]
)
async def test_special_cases_use_existing_search_order(movie, overrides):
    movie.meta.tmdb_id = 42
    movie.meta.update(overrides)
    assert not prep_helpers._can_overlap_movie_search(movie.meta)


@pytest.mark.parametrize(
    ("identifier", "status", "genres"),
    [
        ("tt1234567", 503, []),
        ("tt123", 200, []),
        ("tt12345678901", 200, []),
        ("tt0000000", 200, []),
        ("tt1234567", 200, [{"id": 16}]),
    ],
)
async def test_unreliable_movie_links_do_not_supersede_title_search(identifier, status, genres):
    movie = {"imdb_id": identifier, "genres": genres}
    assert not tmdb._confirmed_movie_link(movie, {"imdb_id": identifier}, httpx.Response(status))
