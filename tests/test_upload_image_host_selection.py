"""Shared screenshot hosting respects trackers' direct image uploads."""

# ruff: noqa: S101

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiofiles
import pytest

import upload
from src.meta import Meta
from src.temp_paths import screenshots_dir


@pytest.mark.asyncio
@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize(
    "trackers, tracker_config, hosting_mode",
    [
        (["ANIMEZ"], {}, "native"),
        (["ANIMEZ", "AITHER"], {}, "shared"),
        (["HDBITS"], {}, "native"),
        (["HDBITS"], {"HDBITS": {"img_rehost": True}}, "native"),
        (["HDBITS"], {"HDBITS": {"img_rehost": False}}, "shared"),
        (["HDBITS", "AITHER"], {}, "shared"),
        (["PTERCLUB"], {}, "shared"),
        (["PTERCLUB"], {"PTERCLUB": {"img_rehost": True}}, "native"),
        (["PTERCLUB"], {"PTERCLUB": {"img_rehost": False}}, "shared"),
        (["HDBITS", "PTERCLUB"], {"PTERCLUB": {"img_rehost": True}}, "native"),
        (["HDBITS", "PTERCLUB"], {}, "shared"),
        (["HDBITS", "PTERCLUB"], {"HDBITS": {"img_rehost": False}, "PTERCLUB": {"img_rehost": True}}, "shared"),
        (["PTERCLUB", "AITHER"], {"PTERCLUB": {"img_rehost": True}}, "shared"),
        (["TORRENTLEECH"], {"TORRENTLEECH": {"img_rehost": True, "api_upload": False}}, "shared"),
        (["TORRENTLEECH"], {"TORRENTLEECH": {"img_rehost": True, "api_upload": True}}, "shared"),
        (["HDBITS", "TORRENTLEECH"], {"TORRENTLEECH": {"img_rehost": True}}, "shared"),
        (["AITHER"], {}, "shared"),
        (["PEERGARDEN"], {}, "native"),
        (["PEERGARDEN", "AITHER"], {}, "shared"),
        (["PEERGARDEN"], {}, "review"),
    ],
)
async def test_shared_screenshot_hosting(tmp_path, monkeypatch, debug, trackers, tracker_config, hosting_mode):
    meta = Meta(
        base_dir=str(tmp_path),
        uuid="example-release",
        path=str(tmp_path / "Example.Show.S02.1080p.WEB-DL.H.264-GROUP"),
        title="Example Show",
        category="TV",
        tv_pack=1,
        trackers=trackers,
        screens=12,
        cutoff=12,
        debug=debug,
        unattended=True,
        nohash=True,
        we_checked_them_all=True,
    )
    screenshot = screenshots_dir(tmp_path, meta.uuid) / "screen.png"
    edited_paths = [screenshot.with_name("replacement.png"), screenshot.with_name("addition.png")]
    if hosting_mode == "review":
        for path in edited_paths:
            path.write_bytes(b"png")
        (screenshot.parent.parent / "screenshot_review.json").write_text(
            json.dumps({"remote_replacements": {"remote-0": edited_paths[0].name}, "remote_additions": [{"id": "remote-add-1", "file": edited_paths[1].name}]}),
            encoding="utf-8",
        )
        meta.screens = 1
        meta.image_list = [{"raw_url": "https://images.example/original.png", "web_url": "https://images.example/original"}]

    def take_screenshots(*_args, **_kwargs):
        screenshot.write_bytes(b"png")

    def host_screenshots(*_args, **_kwargs):
        if hosting_mode == "review":
            return [{"raw_url": f"https://images.example/{path.name}", "web_url": f"https://images.example/{path.stem}"} for path in edited_paths], len(edited_paths)
        meta.image_list = [
            {"img_url": "https://images.example/screen.png", "raw_url": "https://images.example/screen.png", "web_url": "https://images.example/screen"}
        ] * meta.screens
        return None

    screenshots = AsyncMock(side_effect=take_screenshots)
    hosting = AsyncMock(side_effect=host_screenshots)
    monkeypatch.setattr(upload, "aiofiles", aiofiles, raising=False)
    defaults = {} if trackers == ["ANIMEZ"] else {"img_host_1": "ptscreens"}
    monkeypatch.setattr(upload, "config", {"DEFAULT": defaults, "TRACKERS": {"HDBITS": {}, "PTERCLUB": {}, **tracker_config}})
    monkeypatch.setattr(upload, "Prep", lambda **_kwargs: SimpleNamespace(gather_prep=AsyncMock(return_value=meta)))
    monkeypatch.setattr(upload.TrackerSetup, "filter_unsupported_trackers", lambda _self, _meta: None)
    monkeypatch.setattr(upload, "name_manager", SimpleNamespace(get_name=AsyncMock(return_value=("Example", "Example", "Example", []))), raising=False)
    monkeypatch.setattr(upload, "gen_desc", AsyncMock(return_value=meta))
    monkeypatch.setattr(upload.UploadHelper, "get_confirmation", AsyncMock(return_value=True))
    monkeypatch.setattr(upload, "validate_tracker_logins", AsyncMock())
    monkeypatch.setattr(upload.TrackerStatusManager, "process_all_trackers", AsyncMock(return_value=len(trackers)))
    monkeypatch.setattr(upload, "write_meta_file", AsyncMock())
    monkeypatch.setattr(upload, "_publish_webui_preview_target", Mock())
    monkeypatch.setattr(upload, "get_early_artifact_tasks", lambda _uuid: (asyncio.sleep(0), asyncio.sleep(0)))
    monkeypatch.setattr(upload, "takescreens_manager", SimpleNamespace(screenshots=screenshots), raising=False)
    monkeypatch.setattr(upload, "uploadscreens_manager", SimpleNamespace(upload_screens=hosting), raising=False)
    monkeypatch.setattr(upload.cleanup_manager, "reset_terminal", Mock())

    assert await upload.process_meta(meta, str(tmp_path)) is True
    screenshots.assert_awaited_once()
    assert screenshots.await_args.kwargs["cleanup_after_capture"] is False
    assert screenshot.read_bytes() == b"png"
    if hosting_mode == "review":
        hosting.assert_awaited_once()
        assert hosting.await_args.args[5] == [str(path) for path in edited_paths]
        assert [image["source_file"] for image in meta.image_list] == [path.name for path in edited_paths]
        assert meta.screens == len(edited_paths)
    elif hosting_mode == "shared":
        hosting.assert_awaited_once()
    else:
        hosting.assert_not_awaited()
        assert meta.image_list == []
    assert meta.skip_imghost_upload is False


@pytest.mark.parametrize(
    "active, default, valid",
    [
        (None, "ANIMEZ", True),
        (["animez"], "AITHER", True),
        (["ANIMEZ", "AITHER"], "ANIMEZ", False),
        (None, ["ANIMEZ", "AITHER"], False),
        (["AITHER"], "ANIMEZ", False),
        (["ANIMEZ", "HDBITS"], "AITHER", True),
        (["ANIMEZ", "PTERCLUB"], "AITHER", False),
    ],
)
@pytest.mark.parametrize("override", [None, "imgbb"])
def test_startup_validates_external_keys_for_effective_trackers(active, default, valid, override):
    from src.configvalidator import validate_config

    config = {"DEFAULT": {"tmdb_api": "mock", "img_host_1": "imgbb", "imgbb_api": ""}, "TRACKERS": {"default_trackers": default}}
    success, errors, _ = validate_config(config, active, override)
    assert success is valid, errors
    assert any("imgbb_api" in error for error in errors) is not valid


@pytest.mark.parametrize("target", ["PTERCLUB", "HDBITS"])
@pytest.mark.parametrize("rehost", [True, False])
def test_native_host_configuration_is_respected_at_startup(target, rehost):
    from src.configvalidator import validate_config

    config = {"DEFAULT": {"tmdb_api": "mock", "img_host_1": "imgbb"}, "TRACKERS": {target: {"img_rehost": rehost}}}
    valid, _, _ = validate_config(config, ["ANIMEZ", target])
    assert valid is rehost


@pytest.mark.parametrize("defaults", ["ANIMEZ,AITHER", ["ANIMEZ", "AITHER"]])
@pytest.mark.parametrize(
    "args, valid",
    [
        (["--trackers-remove", "AITHER"], True),
        ([], False),
        (["--trackers", "ANIMEZ,AITHER", "--trackers-remove", "aither"], True),
        (["--trackers-remove", "ANIMEZ"], False),
    ],
)
def test_startup_applies_tracker_removals_after_resolving_defaults(defaults, args, valid):
    from src.args import Args
    from src.configvalidator import validate_config

    config = {"DEFAULT": {"tmdb_api": "mock", "screens": 6, "img_host_1": "imgbb", "imgbb_api": ""}, "TRACKERS": {"default_trackers": defaults}}
    meta, _, _ = Args(config).parse(["Example.mkv", *args])
    success, errors, _ = validate_config(config, meta.trackers or None, trackers_remove=meta.trackers_remove)
    assert success is valid, errors
    assert any("imgbb_api" in error for error in errors) is not valid
