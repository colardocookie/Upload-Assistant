# ruff: noqa: S101
"""Only live tracker metadata requests should wait for or renew a cooldown."""

from types import SimpleNamespace

import pytest

from src import get_tracker_data, metadata_cache
from src.get_tracker_data import TrackerDataManager
from src.meta import Meta


@pytest.fixture
def lookup(tmp_path, monkeypatch):
    sites = ("PASSTHEPOPCORN", "AITHER", "BLUTOPIA")
    config = {"DEFAULT": {}, "TRACKERS": {site: {"use_for_search": True} for site in sites}}
    manager = TrackerDataManager(config)
    calls, delays = [], []
    now = 1_000.0

    async def wait(seconds):
        nonlocal now
        delays.append(seconds)
        now += seconds

    async def fetch(name, _instance, meta, *_args, torrent_id):
        calls.append((name, torrent_id))
        meta.imdb_id = int(torrent_id)
        if name == "PASSTHEPOPCORN":
            meta.description = "Fictional description"
        return meta, torrent_id != "0"

    async def run(**ids):
        meta = Meta(base_dir=str(tmp_path), uuid="fictional", tracker_ids=ids, unattended=True)
        return await manager.get_tracker_data(None, meta, "Fictional", "Fictional")

    for site in sites:
        monkeypatch.setitem(get_tracker_data.tracker_class_map, site, lambda **_kwargs: object())
    monkeypatch.setattr(manager.tracker_meta_manager, "update_metadata_from_tracker", fetch)
    monkeypatch.setattr(get_tracker_data, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(get_tracker_data.asyncio, "sleep", wait)
    stamps = tmp_path / "data" / "banned" / "tracker_timestamps.json"
    return run, calls, delays, stamps, config


@pytest.mark.asyncio
@pytest.mark.parametrize(("site", "tracker_id"), [("PASSTHEPOPCORN", "11"), ("AITHER", "22"), ("AITHER", "0")])
async def test_cache_hit_skips_wait_and_preserves_last_request(lookup, site, tracker_id):
    run, calls, delays, stamps, _ = lookup
    original = await run(**{site: tracker_id})
    before = stamps.read_bytes()
    metadata_cache.clear_memory_cache()
    replay = await run(**{site: tracker_id})

    assert replay.matched_tracker == original.matched_tracker
    assert replay.imdb_id == original.imdb_id
    assert replay.description == original.description
    assert calls == [(site, tracker_id)]
    assert delays == []
    assert stamps.read_bytes() == before
    stamps.unlink()
    await run(**{site: tracker_id})
    assert not stamps.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["disabled", "expired", "other_id", "bypass"])
async def test_cache_miss_respects_live_request_cooldown(lookup, monkeypatch, reason):
    run, calls, delays, _, config = lookup
    await run(AITHER="22")
    if reason == "disabled":
        config["DEFAULT"]["tracker_metadata_cache_enabled"] = False
    elif reason == "expired":
        monkeypatch.setattr(metadata_cache, "time", SimpleNamespace(time=lambda: 1e12))
    elif reason == "bypass":
        monkeypatch.setattr(metadata_cache, "_RUN_DISABLED", True)
    request_id = "33" if reason == "other_id" else "22"
    await run(AITHER=request_id)

    assert calls == [("AITHER", "22"), ("AITHER", request_id)]
    assert delays == [15]


@pytest.mark.asyncio
async def test_mixed_candidates_wait_for_live_miss_and_rank_with_cached_hit(lookup):
    run, calls, delays, _, _config = lookup
    await run(PASSTHEPOPCORN="11", AITHER="22")
    calls.clear()

    result = await run(PASSTHEPOPCORN="11", AITHER="33")

    assert delays == [15]
    assert calls == [("AITHER", "33")]
    assert result.matched_tracker == "PASSTHEPOPCORN"
    assert result.imdb_id == 11
    assert result.uuid == "fictional"


@pytest.mark.asyncio
async def test_available_candidates_preserve_existing_priority(lookup):
    run, calls, delays, _, _config = lookup
    await run(PASSTHEPOPCORN="11")
    calls.clear()

    result = await run(PASSTHEPOPCORN="11", AITHER="22")

    assert delays == []
    assert calls == [("AITHER", "22")]
    assert result.matched_tracker == "AITHER"
