# ruff: noqa: S101

import asyncio
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

import upload
from bin.get_mediainfo import MediaInfoBinaryManager
from src.webui_paths import ROOTS_ENV


def test_update_notification_reuses_successful_check_during_cooldown(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(upload, "STATE_DIR", tmp_path)
    monkeypatch.setattr(upload, "CODE_DIR", tmp_path)
    monkeypatch.setattr(upload, "get_local_version", lambda _path: "v1.0")
    fetch = AsyncMock(return_value=("v2.0", '__version__ = "v2.0"'))
    monkeypatch.setattr(upload, "get_remote_version", fetch)
    monkeypatch.setattr(upload, "config", {"DEFAULT": {"update_notification": True, "update_notification_cache_hours": 4}})

    assert asyncio.run(upload.update_notification()) == "v1.0"
    assert asyncio.run(upload.update_notification()) == "v1.0"
    fetch.assert_awaited_once()


def test_update_notification_cache_expires_after_configured_interval(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(upload, "STATE_DIR", tmp_path)
    monkeypatch.setattr(upload, "time", type("Clock", (), {"time": staticmethod(lambda: 14_401)})())
    upload._update_notification_cache_path().write_text('{"checked_at": 0, "remote_version": "v2.0", "remote_content": "content"}', encoding="utf-8")

    assert upload._read_update_notification_cache(4) is None


@pytest.fixture
def startup(tmp_path, monkeypatch):
    media = tmp_path / "Fictional.mkv"
    media.touch()
    monkeypatch.setattr(sys, "argv", ["upload.py", str(media)])
    monkeypatch.delenv(ROOTS_ENV, raising=False)
    settings = {"DEFAULT": {"update_notification": True, "history_enabled": False}, "TRACKERS": {}}
    monkeypatch.setattr(upload, "config", settings)
    monkeypatch.setattr(upload, "_initial_config", settings)
    monkeypatch.setattr(upload, "_config_loaded_once", False)
    monkeypatch.setattr(upload, "_is_webui_mode", False)
    monkeypatch.setattr(upload, "STATE_DIR", tmp_path)
    monkeypatch.setattr(upload, "get_local_version", lambda _path: "v1.0")
    monkeypatch.setattr(upload, "load_heavy_globals", Mock())
    monkeypatch.setattr(upload, "configured_binary", lambda *_args: True)
    monkeypatch.setattr("src.configvalidator.validate_config", lambda *_args: (True, [], []))
    monkeypatch.setattr("src.stats.configure_stats", Mock())
    monkeypatch.setattr(upload.upload_history, "configure_history", Mock())
    monkeypatch.setattr(upload.cleanup_manager, "reset_terminal", Mock())
    monkeypatch.setattr(MediaInfoBinaryManager, "ensure_mediainfo_binary", AsyncMock())

    def parse(_args, meta):
        meta.path = str(media)
        return meta, None, None

    monkeypatch.setattr(upload, "parser", SimpleNamespace(parse=parse))
    queue = AsyncMock(return_value=([], None))
    monkeypatch.setattr(upload.QueueManager, "handle_queue", queue)
    return queue


@pytest.mark.asyncio
async def test_slow_update_never_blocks_preparation_or_exit(startup, tmp_path, monkeypatch):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def block(_request):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    client = httpx.AsyncClient(transport=httpx.MockTransport(block))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_kwargs: client)

    observed = []

    async def prepare(_path, meta, _paths, _base_dir):
        await started.wait()
        observed.append((meta.current_version, meta.ua_signature, cancelled.is_set()))
        return [], None

    startup.side_effect = prepare
    await asyncio.wait_for(upload.do_the_thing(str(tmp_path)), timeout=5)

    startup.assert_awaited_once()
    assert observed == [("v1.0", "Upload-Assistant v1.0", False)]
    assert cancelled.is_set() and client.is_closed
    assert not upload._update_notification_cache_path().exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["disabled", "webui-child"])
async def test_upload_skips_redundant_update_checks(startup, tmp_path, monkeypatch, mode):
    if mode == "disabled":
        upload.config["DEFAULT"]["update_notification"] = False
    else:
        monkeypatch.setenv(ROOTS_ENV, json.dumps([str(tmp_path)]))
    check = AsyncMock()
    monkeypatch.setattr(upload, "update_notification", check)

    await upload.do_the_thing(str(tmp_path))

    startup.assert_awaited_once()
    assert startup.await_args.args[1].current_version == "v1.0"
    check.assert_not_called()


@pytest.mark.asyncio
async def test_completed_update_caches_and_displays_changelog(tmp_path, monkeypatch):
    content = '__version__ = "v2.0"\n"""Fictional update notes"""'
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200, text=content)))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_kwargs: client)
    monkeypatch.setattr(upload, "STATE_DIR", tmp_path)
    monkeypatch.setattr(upload, "config", {"DEFAULT": {"verbose_notification": True}})
    monkeypatch.setattr(upload, "logger", Mock())

    assert await upload.update_notification("v1.0") == "v1.0"

    assert upload._read_update_notification_cache(4) == ("v2.0", content)
    upload.logger.info.assert_any_call("Fictional update notes")
