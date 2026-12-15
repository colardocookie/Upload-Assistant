# ruff: noqa: S101
import gzip
import hashlib
import json
import sys
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import bencodepy
import httpx
import pytest
from PIL import Image

from src import screenshot_manifest, webui_events
from src.anidb_titles import ANIDB_TITLES_URL, ARM_IDS_URL, clear_anidb_title_cache, parse_anidb_main_titles, resolve_anidb_main_title
from src.exceptions import TrackerRuleError
from src.meta import Meta
from src.torrent_manifest import TorrentManifest
from src.trackers.AVISTAZ.animez import AnimeZ, AnimeZFormValues, AnimeZSelection, AnimeZTracker, AnimeZUploadError
from src.trackers.animez import main, prepare, verify
from src.trackersetup import http_trackers, tracker_class_map
from src.uphelper import UploadHelper

INFO = {b"name": b"Example.mkv", b"length": 12, b"private": 1, b"piece length": 16384, b"pieces": b"x" * 20, b"source": b"UA"}
FINAL = {**INFO, b"source": b"fictional", b"entropy": 73}
RECORD: dict[str, Any] = {"anime_id": 42, "mal_id": 123, "title": "Example", "year": 2026, "format_name": "TV"}


def write(path: Path, info: dict[bytes, Any], **extra: Any) -> Path:
    path.write_bytes(bencodepy.encode({b"announce": b"https://tracker.animez.to/announce", b"info": info, **{k.encode(): v for k, v in extra.items()}}))
    return path


def test_verify_original_bytes(tmp_path: Path):
    base = write(tmp_path / "base", INFO)
    published = write(tmp_path / "final", FINAL)
    before = published.read_bytes()
    expected = hashlib.sha1(bencodepy.encode(FINAL), usedforsecurity=False).hexdigest()
    assert verify(base, published, source="fictional", expected_hash=expected.upper()) == expected
    assert published.read_bytes() == before
    assert expected != verify(base, base)
    with pytest.raises(ValueError, match="source"):
        verify(base, published, source="wrong")
    with pytest.raises(ValueError, match="hash"):
        verify(base, published, expected_hash="a" * 40)


@pytest.mark.parametrize(
    ("key", "value"),
    [(b"private", 0), (b"name", b"Other.mkv"), (b"length", 13), (b"pieces", b"y" * 20), (b"piece length", 32768), (b"source", b""), (b"meta version", 2), (b"unverified", 1)],
)
def test_torrent_mismatch(tmp_path: Path, key: bytes, value: Any):
    with pytest.raises(ValueError):
        verify(write(tmp_path / "base", INFO), write(tmp_path / "final", {**FINAL, key: value}))


@pytest.mark.parametrize(
    "extra",
    [
        {"announce": b"https://animez.to.invalid/private"},
        {"announce": b"https://animez.to@other.invalid/private"},
        {"announce-list": [[b"https://other.invalid/private"]]},
        {"url-list": b"https://other.invalid/private"},
    ],
)
def test_unexpected_trackers(tmp_path: Path, extra: dict[str, Any]):
    with pytest.raises(ValueError, match="announce") as error:
        verify(write(tmp_path / "base", INFO), write(tmp_path / "final", FINAL, **extra))
    assert "private" not in str(error.value)


def test_multifile(tmp_path: Path):
    info: dict[bytes, Any] = dict(FINAL)
    del info[b"length"]
    files = [{b"path": [name], b"length": 6} for name in (b"A.mkv", b"B.mkv")]
    info[b"files"] = files
    base = write(tmp_path / "base", info)
    assert verify(base, base)
    files.reverse()
    with pytest.raises(ValueError, match="payload"):
        verify(base, write(tmp_path / "final", info))
    for name in (b"notes.nfo", b"..", b".pad", b"A.mkv", b"a/b.mkv"):
        files[0][b"path"] = [name]
        with pytest.raises(ValueError):
            verify(base, write(tmp_path / "final", info))


@pytest.mark.parametrize("raw", [b"denied", b"<html>login</html>", b"d4:infodee", b"d1:ai1e1:ai2ee"])
def test_invalid_download(tmp_path: Path, raw: bytes):
    published = tmp_path / "final"
    published.write_bytes(raw)
    with pytest.raises(ValueError, match="private v1"):
        verify(write(tmp_path / "base", INFO), published)


@pytest.fixture
def job(tmp_path: Path) -> Path:
    job = tmp_path / "tmp" / "sample"
    screens = job / "screenshots"
    screens.mkdir(parents=True)
    write(job / "BASE.torrent", INFO)
    (job / "meta.json").write_text(
        json.dumps(
            {
                "mal_id": 123,
                "category": "TV",
                "episode": "E00",
                "season": 2,
                "resolution": "1080p",
                "video_width": 32,
                "video_height": 16,
                "tag": "-Group",
                "audio_languages": ["Japanese"],
                "subtitle_languages": None,
            }
        )
    )
    (job / "MEDIAINFO_CLEANPATH.txt").write_text("General\nVideo\nAudio #1\n")
    paths = []
    for i in range(6):
        path = screens / f"{i}.png"
        Image.new("RGB", (32, 16), (i, 0, 0)).save(path)
        paths.append(path)
    screenshot_manifest.register(tmp_path, job.name, paths, "main")
    return job


def update(job: Path, **changes: Any):
    path = job / "meta.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **changes}))


def test_preview(job: Path):
    preview = prepare(job, **RECORD)
    assert preview["name"] == "Example - 00 (2026) [Group]"
    assert len(preview["screenshots"]) == 6
    assert preview["subtitles"] is None
    update(job, episode="E100")
    assert " - 100 " in prepare(job, **RECORD)["name"]
    update(job, episode="", tv_pack=True)
    assert prepare(job, episodes="01-12", **RECORD)["name"] == "Example (Season 02) - 01-12 (2026) [Group]"
    update(job, category="MOVIE", tv_pack=False)
    assert prepare(job, **{**RECORD, "format_name": "MOVIE"})["name"] == "Example (2026) [Group]"


def test_manifest_preview(job: Path, monkeypatch: pytest.MonkeyPatch):
    manifest = TorrentManifest(job.parent.parent, job.name)
    entry = manifest.register(job / "BASE.torrent", "base", "test", make_default=True)
    before = manifest.path.read_bytes()
    assert prepare(job, **RECORD)["base"] == entry.file
    monkeypatch.setattr(TorrentManifest, "_is_oversized", staticmethod(lambda _: True))
    with pytest.raises(ValueError, match="manifest"):
        prepare(job, **RECORD)
    assert manifest.path.read_bytes() == before


@pytest.mark.parametrize("changes", [{"mal_id": 999}, {"episode": "E01-E03"}, {"tv_pack": True}, {"resolution": "1080i"}, {"audio_languages": []}, {"video_width": 31}])
def test_inconsistent_job(job: Path, changes: dict[str, Any]):
    update(job, **changes)
    with pytest.raises(ValueError):
        prepare(job, **RECORD)


def test_missing_assets(job: Path):
    report = job / "MEDIAINFO_CLEANPATH.txt"
    report.write_text("General")
    with pytest.raises(ValueError, match="MediaInfo"):
        prepare(job, **RECORD)
    report.write_text("General\nVideo\nAudio\n")
    a, b, *_ = screenshot_manifest.files(job.parent.parent, job.name, "main")
    b.write_bytes(a.read_bytes())
    with pytest.raises(ValueError, match="distinct"):
        prepare(job, **RECORD)


def test_cli_preview(job: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    update(job, episode="E01-E06", tv_pack=True)
    argv = ["animez", "prepare", str(job), "--anime-id", "42", "--mal-id", "123", "--title", "Example (2026) [Group]", "--year", "2026", "--format", "ONA"]
    monkeypatch.setattr(sys, "argv", argv)
    main()
    result = json.loads(capsys.readouterr().out)
    assert result["name"] == "Example (2026) - 01-06 [Group]"
    assert result["base"] == "BASE.torrent"
    monkeypatch.setattr(sys, "argv", [*argv, "--episodes", "01-08"])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert "conflicts" in capsys.readouterr().err


def test_cli_verify(job: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    published = write(job / "final.torrent", FINAL)
    argv = ["animez", "verify", str(job / "BASE.torrent"), str(published), "--source", "fictional"]
    monkeypatch.setattr(sys, "argv", argv)
    main()
    assert "Matching payload" in capsys.readouterr().out
    write(published, FINAL, announce=b"https://example.invalid/sensitive-value")
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert "sensitive-value" not in capsys.readouterr().err


def test_collection_labels_and_title(job: Path):
    assert prepare(job, **RECORD)["collection"] == "Single"
    with pytest.raises(ValueError, match="Finished TV"):
        prepare(job, airing="finished", **RECORD)
    update(job, episode="E1148-E1186", tv_pack=True, season=33, tag="--ZR-")
    batch = prepare(job, specials=True, **RECORD)
    assert batch["name"] == "Example (Season 33) - 1148-1186 + Specials (2026) [-ZR-]"
    assert batch["collection"] == "Batch"
    with pytest.raises(ValueError, match="ongoing"):
        prepare(job, complete=True, airing="ongoing", **RECORD)
    with pytest.raises(ValueError, match="remux"):
        prepare(job, extras=True, **RECORD)
    update(job, episode="E01-E12", type="REMUX")
    complete = prepare(job, complete=True, extras=True, **RECORD)
    assert complete["name"] == "Example + Extras (2026) [-ZR-]"
    assert complete["collection"] == "Complete"
    assert complete["episodes"] == "01-12"


@pytest.mark.parametrize(
    ("audio", "subs", "tag"),
    [
        (["ja", "eng"], [], "Dual Audio"),
        (["Japanese, French", "English"], [], "Multi Audio"),
        (["English"], [], "English Dubbed"),
        (["Japanese"], ["French"], "RAW"),
        (["Japanese"], ["English"], ""),
        (["Japanese"], [], "RAW"),
    ],
)
def test_anime_language_tags(job: Path, audio: list[str], subs: list[str], tag: str):
    update(job, original_language="ja", audio_languages=audio, subtitle_languages=subs)
    result = prepare(job, **RECORD)
    assert result["name"] == "Example - 00 (2026) [Group]" + (f" [{tag}]" if tag else "")


def test_media_tags_and_compatibility(job: Path):
    report = job / "MEDIAINFO_CLEANPATH.txt"
    report.write_text("General\nVideo\nFormat : HEVC\nBit depth : 10 bits\nHDR format : HDR10+\nAudio #1\nFormat : MLP FBA\n")
    preview = prepare(job, **RECORD)
    assert preview["name"].endswith("[HDR10+] [HEVC] [10-bit]")
    assert any("AC-3" in check for check in preview["manual_checks"])
    report.write_text(report.read_text() + "Audio #2\nFormat : AC-3\n")
    assert not any("AC-3" in check for check in prepare(job, **RECORD)["manual_checks"])


@pytest.mark.parametrize(
    ("field", "error"), [("Format : AV1", "video codec"), ("Bit depth : 12 bits", "10-bit"), ("Format : VP9", "video codec"), ("Audio #2\nFormat : Vorbis", "audio codec")]
)
def test_invalid_media(job: Path, field: str, error: str):
    (job / "MEDIAINFO_CLEANPATH.txt").write_text(f"General\nVideo\n{field}\nAudio\nFormat : AAC\n")
    with pytest.raises(ValueError, match=error):
        prepare(job, **RECORD)


def test_bitrate_exception(job: Path):
    (job / "MEDIAINFO_CLEANPATH.txt").write_text("General\nVideo\nFormat : AVC\nAudio\nFormat : AAC LC\nBit rate : 96 kb/s\n")
    update(job, type="WEBRIP")
    with pytest.raises(ValueError, match="128"):
        prepare(job, **RECORD)
    update(job, type="WEBDL")
    assert prepare(job, **RECORD)["ua_type"] == "WEBDL"


@pytest.mark.parametrize("extension", ["iso", "m2ts", "webm", "ts", "m4v", "zip", "ass"])
def test_container_rules(job: Path, extension: str):
    write(job / "BASE.torrent", {**INFO, b"name": f"Example.{extension}".encode()})
    with pytest.raises(ValueError, match="private v1"):
        prepare(job, **RECORD)



@pytest.fixture
def animez_transport():
    requests: list[httpx.Request] = []
    replies: dict[str, httpx.Response | httpx.RequestError] = {}
    download = bencodepy.encode({b"announce": b"https://tracker.animez.to/announce/test", b"info": FINAL})

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "animez.to"
        requests.append(request)
        path = request.url.path
        if path in replies:
            response = replies[path]
            if isinstance(response, httpx.RequestError):
                raise response
            return response
        if path == "/upload":
            return httpx.Response(
                200,
                text='<form action="/torrents"><input name="_token" value="fictional"><input name="torrent" type="file"></form>',
            )
        if path == "/torrents":
            return httpx.Response(302, headers={"Location": "/torrents/73/edit"})
        if path == "/torrents/73/edit":
            return httpx.Response(200, text='<form action="/torrents/73"><input name="_token" value="editor-token"></form>')
        if path == "/torrents/73/screenshots":
            return httpx.Response(201, json={"success": True, "image": {"id": len(requests)}})
        if path == "/torrents/73":
            return httpx.Response(303, headers={"Location": "/torrents/73-example"})
        if path == "/torrents/73/download":
            return httpx.Response(200, content=download)
        pytest.fail(f"Unexpected request: {request.method} {path}")

    return httpx.MockTransport(handler), requests, replies, download


UPLOAD_SELECTION: AnimeZSelection = {"anime_id": 42, "mal_id": 123, "title": "Example", "year": 2026, "format_name": "TV"}
UPLOAD_FIELDS = AnimeZFormValues("1080p", "WEB-DL", "single", (80, 45), (45, 50))
TEST_ANNOUNCE = "https://tracker.animez.to/announce/sample"


@pytest.mark.asyncio
@pytest.mark.parametrize("json_receipt", [False, True])
async def test_animez_upload(job: Path, animez_transport: Any, json_receipt: bool):
    transport, requests, replies, downloaded = animez_transport
    if json_receipt:
        replies["/torrents/73"] = httpx.Response(200, json={"success": True, "torrent_url": "https://animez.to/torrents/73"})
        replies["/upload"] = httpx.Response(
            200, text='<meta name="csrf-token" content="fictional"><form action="/torrents"><input name="torrent" type="file"></form>'
        )
    base = job / "BASE.torrent"
    original = base.read_bytes()
    (job / "[ANIMEZ].torrent").write_bytes(b"previously saved")
    async with httpx.AsyncClient(transport=transport, follow_redirects=True) as session:
        session.cookies.set("animez_test_session", "mock-member", domain="animez.to")
        result = await AnimeZ(session).upload(job, UPLOAD_SELECTION, UPLOAD_FIELDS, announce=TEST_ANNOUNCE)
    assert [(request.method, request.url.path) for request in requests] == [
        ("GET", "/upload"),
        ("POST", "/torrents"),
        *[("POST", "/torrents/73/screenshots")] * 6,
        ("POST", "/torrents/73"),
        ("GET", "/torrents/73/download"),
    ]
    draft = requests[1].content
    assert b'name="anime_id"\r\n\r\n42' in draft
    assert b'name="torrent"; filename="upload.torrent"' in draft
    candidate = draft.split(b"Content-Type: application/x-bittorrent\r\n\r\n", 1)[1].split(b"\r\n--", 1)[0]
    assert bencodepy.decode(candidate) == {
        b"announce": TEST_ANNOUNCE.encode(),
        b"info": {key: value for key, value in INFO.items() if key != b"source"},
    }
    assert all(request.headers["X-CSRF-Token"] == "fictional" and b'name="screenshot"' in request.content for request in requests[2:8])
    publish = parse_qs(requests[-2].content.decode())
    assert publish["languages[]"] == ["80", "45"]
    assert publish["subtitles[]"] == ["45", "50"]
    assert publish["_method"] == ["PATCH"]
    assert publish["is_draft"] == ["0"]
    assert publish["collection_type"] == ["single"]
    assert "file_ids[]" not in publish
    assert requests[-1].headers["Cookie"] == "animez_test_session=mock-member"
    assert result.torrent_id == 73
    assert result.torrent == job / "[ANIMEZ].torrent"
    assert result.torrent.read_bytes() == downloaded
    assert result.info_hash == hashlib.sha1(bencodepy.encode(FINAL), usedforsecurity=False).hexdigest()
    assert base.read_bytes() == original
    assert not list(job.glob(".animez-*.torrent"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "response", "draft_id", "calls", "message"),
    [
        ("/upload", httpx.Response(200, text='<meta name="csrf-token" content="login-token">'), None, 1, "upload form"),
        ("/upload", httpx.Response(302, headers={"Location": "/login"}), None, 1, "upload form"),
        ("/torrents", httpx.ReadTimeout("sensitive request"), None, 2, "draft status is unknown"),
        ("/torrents", httpx.Response(302, headers={"Location": "https://elsewhere.invalid/torrents/73/edit"}), None, 2, "confirm a draft"),
        ("/torrents/73/screenshots", httpx.Response(422, json={"success": False}), 73, 3, "attachment"),
        ("/torrents/73/screenshots", httpx.Response(200, json={"success": True, "image": {"id": 12}}), 73, 4, "distinct"),
        ("/torrents/73", httpx.ReadTimeout("sensitive request"), 73, 9, "publish status is unknown"),
        ("/torrents/73", httpx.Response(302, headers={"Location": "/torrents/73/edit"}), 73, 9, "confirm publication"),
        ("/torrents/73", httpx.Response(200, json={"success": True, "url": "/torrents/74"}), 73, 9, "confirm publication"),
        ("/torrents/73", httpx.Response(200, json={"success": False, "url": "/torrents/73"}), 73, 9, "confirm publication"),
        ("/torrents/73/download", httpx.Response(302, headers={"Location": "https://elsewhere.invalid/73.torrent"}), 73, 10, "did not return"),
        ("/torrents/73/download", httpx.Response(200, content=b"<html>login</html>"), 73, 10, "saved and verified"),
    ],
)
async def test_animez_stops_on_unverified_response(
    job: Path, animez_transport: Any, path: str, response: httpx.Response | httpx.RequestError, draft_id: int | None, calls: int, message: str
):
    transport, requests, replies, _ = animez_transport
    replies[path] = response
    output = job / "[ANIMEZ].torrent"
    output.write_bytes(b"previously saved")
    async with httpx.AsyncClient(transport=transport, follow_redirects=True) as session:
        with pytest.raises(AnimeZUploadError, match=message) as caught:
            await AnimeZ(session).upload(job, UPLOAD_SELECTION, UPLOAD_FIELDS, announce=TEST_ANNOUNCE)
    assert caught.value.torrent_id == draft_id
    assert "sensitive" not in str(caught.value)
    assert len(requests) == calls
    assert requests[-1].url.path == path
    assert output.read_bytes() == b"previously saved"
    assert not list(job.glob(".animez-*.torrent"))


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["mismatched payload", "oversized", "missing entropy"])
async def test_animez_rejects_unusable_download(job: Path, animez_transport: Any, monkeypatch: pytest.MonkeyPatch, problem: str):
    transport, _, replies, _ = animez_transport
    if problem == "oversized":
        monkeypatch.setattr("src.trackers.AVISTAZ.animez.MAX_TORRENT", 128)
        content = b"x" * 129
        message = "exceeds"
    else:
        info = dict(FINAL)
        if problem == "missing entropy":
            del info[b"entropy"]
        else:
            info[b"pieces"] = b"z" * 20
        content = bencodepy.encode({b"announce": TEST_ANNOUNCE.encode(), b"info": info})
        message = "saved and verified"
    replies["/torrents/73/download"] = httpx.Response(200, content=content)
    async with httpx.AsyncClient(transport=transport) as session:
        with pytest.raises(AnimeZUploadError, match=message) as caught:
            await AnimeZ(session).upload(job, UPLOAD_SELECTION, UPLOAD_FIELDS, announce=TEST_ANNOUNCE)
    assert caught.value.torrent_id == 73
    assert not (job / "[ANIMEZ].torrent").exists()
    assert not list(job.glob(".animez-*.torrent"))


@pytest.mark.asyncio
@pytest.mark.parametrize("announce", ["https://tracker.animez.to/announce", "https://tracker.animez.to.invalid/announce/sample"])
async def test_animez_checks_announce_before_network(job: Path, animez_transport: Any, announce: str):
    transport, requests, _, _ = animez_transport
    async with httpx.AsyncClient(transport=transport) as session:
        with pytest.raises(ValueError, match="personal HTTPS AnimeZ announce"):
            await AnimeZ(session).upload(job, UPLOAD_SELECTION, UPLOAD_FIELDS, announce=announce)
    assert not requests

@pytest.fixture
def native_job(job: Path) -> Meta:
    state = job.parent.parent
    meta = Meta(json.loads((job / "meta.json").read_text()))
    meta.base_dir = str(state)
    meta.uuid = job.name
    meta.path = state / "Example.mkv"
    meta.title = "Example"
    meta.name = "Example E00"
    meta.type = "WEBDL"
    meta.subtitle_languages = ["English"]
    (job / "meta.json").unlink()
    return meta


@pytest.fixture
def native_catalog() -> dict[str, Any]:
    return {
        "animes": [{"id": 42, "external_ids": {"mal": 123}, "title_romaji": "Example", "title_anidb": "Example", "year": 2026, "format": "TV", "status": "releasing"}],
        "torrents": [{"id": 99, "anime": {"id": 51}, "title": "Other Show"}, {"id": 100, "anime": {"id": 42}, "name": "Example - 3", "file_size": 512}],
    }


@pytest.fixture
def native_tracker(animez_transport: Any, monkeypatch: pytest.MonkeyPatch) -> AnimeZTracker:
    transport, _, _, _ = animez_transport
    assert "ANIMEZ" in http_trackers
    factory = tracker_class_map["ANIMEZ"]
    assert factory is AnimeZTracker
    tracker = factory(config={"TRACKERS": {"ANIMEZ": {"announce_url": TEST_ANNOUNCE}}})

    async def load_cookies(_: Meta, name: str) -> CookieJar:
        assert name == "ANIMEZ"
        cookies = httpx.Cookies()
        cookies.set("fictional_member", "fixture", domain="animez.to")
        return cookies.jar

    async def no_anidb_lookup(_meta: Meta, _record: Any) -> str:
        return ""

    monkeypatch.setattr(tracker.cookie_validator, "load_session_cookies", load_cookies)
    monkeypatch.setattr(tracker, "_session", lambda cookies: httpx.AsyncClient(cookies=cookies, transport=transport))
    monkeypatch.setattr(tracker, "_lookup_anidb_main_title", no_anidb_lookup)
    return tracker


@pytest.mark.asyncio
@pytest.mark.parametrize("publish_rejected", [False, True])
async def test_native_animez_dispatcher(
    job: Path, native_job: Meta, native_tracker: AnimeZTracker, native_catalog: dict[str, Any], animez_transport: Any, publish_rejected: bool
):
    _, requests, replies, downloaded = animez_transport
    replies["/search"] = httpx.Response(200, json=native_catalog)
    replies["/upload"] = httpx.Response(200, text="""
        <form action="/torrents">
          <input name="_token" value="fictional"><input name="torrent" type="file">
          <select name="collection_type"><option value="10">Single</option></select>
          <select name="rip_type"><option value="20">WEB-DL</option></select>
          <select name="languages[]"><option value="101">Japanese</option></select>
        </form>""")
    replies["/torrents/73/edit"] = httpx.Response(200, text="""
        <form action="/torrents/73">
          <input name="_token" value="editor-token">
          <select name="rip_type"><option value="21">WEB-DL</option></select>
          <select name="subtitle_languages[]"><option value="46">English</option></select>
        </form>""")
    assert await native_tracker.validate_credentials(native_job)
    assert native_tracker.get_additional_checks(native_job)
    assert await native_tracker.search_existing(native_job) == [{"id": 100, "name": "Example - 3", "size": 512, "link": "https://animez.to/torrents/100"}]
    assert requests[-1].url.params.get("type") == "anime"
    preview = await native_tracker.get_payload_preview(native_job)
    assert preview.name == "Example - 00 (2026) [Group]"
    rip = preview.find("rip_type")
    assert rip is not None and rip.value == "WEB-DL"
    if publish_rejected:
        replies["/torrents/73"] = httpx.Response(422, json={"errors": {"rip_type": ["private"], "private-field": ["private"]}})
    assert await native_tracker.upload(native_job) is not publish_rejected
    status = native_job.tracker_status["ANIMEZ"]
    assert status["torrent_id"] == 73
    output = job / "[ANIMEZ].torrent"
    publish = next(req for req in requests if req.url.path == "/torrents/73")
    values = parse_qs(publish.content.decode())
    assert values["name"] == [preview.name]
    assert values["rip_type"] == ["21"]
    assert values["collection_type"] == ["10"]
    assert values["languages[]"] == ["101"]
    assert values["subtitle_languages[]"] == ["46"]
    assert values["_token"] == ["editor-token"]
    assert values["episode_start"] == ["0"]
    if publish_rejected:
        assert "HTTP 422, fields: rip_type" in status["status_message"]
        assert "private" not in status["status_message"]
        assert not output.exists()
    else:
        assert output.read_bytes() == downloaded
        assert requests[-1].url.path == "/torrents/73/download"


@pytest.mark.asyncio
async def test_native_animez_debug_and_missing_mal(native_job: Meta, native_tracker: AnimeZTracker, animez_transport: Any):
    _, requests, _, _ = animez_transport
    native_job.debug = True
    assert await native_tracker.validate_credentials(native_job)
    assert await native_tracker.search_existing(native_job) == []
    assert await native_tracker.upload(native_job)
    assert native_job.tracker_status["ANIMEZ"]["skip_client_injection"]
    assert not requests
    native_job.mal_id = 0
    with pytest.raises(TrackerRuleError, match="MyAnimeList ID"):
        native_tracker.get_additional_checks(native_job)
    assert not await native_tracker.upload(native_job)


@pytest.mark.asyncio
async def test_native_animez_rejects_wrong_catalog_id(native_job: Meta, native_tracker: AnimeZTracker, animez_transport: Any):
    _, requests, replies, _ = animez_transport
    replies["/search"] = httpx.Response(200, json={"animes": [{"id": 42, "external_ids": {"mal": 999}, "title": "Example", "year": 2026, "format": "TV"}]})
    assert not await native_tracker.upload(native_job)
    assert "matched MAL 123" in native_job.tracker_status["ANIMEZ"]["status_message"]
    assert [(request.method, request.url.path) for request in requests] == [("GET", "/search")]


@pytest.mark.asyncio
async def test_native_animez_asks_for_ambiguous_catalog_match(
    native_job: Meta, native_tracker: AnimeZTracker, native_catalog: dict[str, Any], animez_transport: Any
):
    _, requests, replies, _ = animez_transport
    native_catalog["animes"].append({**native_catalog["animes"][0], "id": 43, "title": "Alternate entry"})
    replies["/search"] = httpx.Response(200, json=native_catalog)
    native_job.answers = {"animez.entry": "43"}
    assert await native_tracker.upload(native_job)
    draft = next(req for req in requests if req.url.path == "/torrents")
    assert b'name="anime_id"\r\n\r\n43' in draft.content

@pytest.mark.parametrize(
    ("title", "year", "metadata", "options", "expected"),
    [
        ("Jujutsu Kaisen: Shimetsu Kaiyuu Zenpen", 2026, {"episode": "E09", "tag": "-SubsPlease"}, {},
         "Jujutsu Kaisen: Shimetsu Kaiyuu Zenpen - 09 (2026) [SubsPlease]"),
        ("Vigilante: Boku no Hero Academia Illegals (2026)", 2026, {"episode": "E01", "tag": "-SubsPlease"}, {},
         "Vigilante: Boku no Hero Academia Illegals (2026) - 01 [SubsPlease]"),
        ("Meitantei Conan", 1996, {"episode": "E1148-E1186", "tv_pack": True, "season": 33, "tag": "-SubsPlease"}, {},
         "Meitantei Conan (Season 33) - 1148-1186 (1996) [SubsPlease]"),
        ("Sousou no Frieren (2026)", 2026, {"episode": "E01-E05", "tv_pack": True, "season": 2, "tag": "--ZR-", "audio_languages": ["Japanese", "English"]}, {},
         "Sousou no Frieren (2026) - 01-05 [-ZR-] [Dual Audio]"),
        ("Crayon Shin-chan", 1992, {"episode": "E01-E57", "tv_pack": True, "season": 1, "tag": "-BuriBuri", "bit_depth": 10}, {"specials": True},
         "Crayon Shin-chan - 01-57 + Specials (1992) [BuriBuri] [10-bit]"),
        ("Cowboy Bebop", 1998, {"episode": "E01-E26", "tv_pack": True, "season": 1, "tag": "--ZR-", "type": "REMUX", "audio_languages": ["Japanese", "English"]},
         {"complete": True, "extras": True}, "Cowboy Bebop + Extras (1998) [-ZR-] [Dual Audio]"),
    ],
)
def test_member_guide_titles(job: Path, title: str, year: int, metadata: dict[str, Any], options: dict[str, Any], expected: str):
    update(job, original_language="ja", subtitle_languages=["English"], **metadata)
    assert prepare(job, **{**RECORD, "title": title, "year": year, **options})["name"] == expected


@pytest.mark.asyncio
async def test_animez_confirms_exact_main_title_when_catalog_only_has_romaji(
    job: Path, native_job: Meta, native_tracker: AnimeZTracker, native_catalog: dict[str, Any], animez_transport: Any
):
    _, requests, replies, _ = animez_transport
    del native_catalog["animes"][0]["title_anidb"]
    replies["/search"] = httpx.Response(200, json=native_catalog)
    native_job.unattended = True
    preview = await native_tracker.get_payload_preview(native_job)
    assert preview.name == "[Provisional] Example - 00 (2026) [Group]"
    provisional = preview.find("provisional_name")
    assert provisional is not None and provisional.value == "Example - 00 (2026) [Group]"
    deferred_name = preview.find("name")
    assert deferred_name is not None and deferred_name.kind == "deferred" and "AniDB" in deferred_name.note
    assert not await native_tracker.upload(native_job)
    assert all(request.method == "GET" for request in requests)
    native_job.answers = {"animez.title": "Verified Main Title (2026)"}
    preview = await native_tracker.get_payload_preview(native_job)
    assert preview.name == "Verified Main Title (2026) - 00 [Group]"
    assert preview.find("provisional_name") is None
    confirmed_name = preview.find("name")
    assert confirmed_name is not None and confirmed_name.kind == "readonly" and confirmed_name.value == preview.name
    assert await native_tracker.upload(native_job)
    draft = next(req for req in requests if req.url.path == "/torrents")
    assert f'name="name"\r\n\r\n{preview.name}'.encode() in draft.content
    publish = next(req for req in requests if req.url.path == "/torrents/73")
    assert parse_qs(publish.content.decode())["name"] == [preview.name]
    assert {path.name for path in job.glob("*.json")} == {"screenshot_manifest.json"}


@pytest.mark.asyncio
async def test_animez_webui_confirmation_asks_anidb_title_and_matches_submission(
    job: Path,
    native_job: Meta,
    native_tracker: AnimeZTracker,
    native_catalog: dict[str, Any],
    animez_transport: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    _, requests, replies, _ = animez_transport
    del native_catalog["animes"][0]["title_anidb"]
    replies["/search"] = httpx.Response(200, json=native_catalog)
    native_job.trackers = ["ANIMEZ"]
    native_job.path = str(native_job.path)
    monkeypatch.setenv(webui_events.GUI_EVENTS_ENV, "1")
    monkeypatch.setenv(webui_events.GUI_EVENT_NONCE_ENV, "animez-preview-test")
    monkeypatch.setattr(webui_events, "_current_item", None)

    asked: list[tuple[str, Any]] = []

    def fake_ask_string(prompt: str, default: Any = None) -> str:
        prompt_id = webui_events.prompt_open("text", prompt, default=default)
        try:
            asked.append((prompt, default))
            return "Verified Main Title (2026)"
        finally:
            webui_events.prompt_close(prompt_id)

    monkeypatch.setattr("src.manual_input.cli_ui.ask_string", fake_ask_string)
    monkeypatch.setattr("src.uphelper.cli_ui.read_input", lambda: "yes")

    helper = UploadHelper({"DEFAULT": {"sfx_on_prompt": False}, "TRACKERS": {"ANIMEZ": {"announce_url": TEST_ANNOUNCE}}})
    helper.tracker_class_map = {"ANIMEZ": lambda config: native_tracker}

    assert await helper.get_confirmation(native_job) is True
    assert asked == [("Confirm the exact AniDB main title for AnimeZ", "Example")]

    prefix = webui_events.event_prefix("animez-preview-test")
    events = [json.loads(line[len(prefix) :]) for line in capsys.readouterr().out.splitlines() if line.startswith(prefix)]
    open_events = [event for event in events if event["kind"] == "prompt" and event["action"] == "open"]
    field_event = next(event for event in open_events if event["context"].get("title") == "AnimeZ AniDB main title")
    assert field_event["default"] == "Example"
    assert field_event["context"]["summary"]["Provisional title"] == "Example - 00 (2026) [Group]"
    confirm_ctx = next(event["context"] for event in open_events if event["context"].get("kind") == "confirm")
    expected = "Verified Main Title (2026) - 00 [Group]"
    assert confirm_ctx["release_names"] == {"ANIMEZ": expected}
    assert confirm_ctx["payloads"][0]["tracker"] == "ANIMEZ"
    assert confirm_ctx["payloads"][0]["name"] == expected
    assert "payload_notice" not in confirm_ctx
    assert all(request.method == "GET" for request in requests)

    assert await native_tracker.upload(native_job)
    assert len(asked) == 1
    draft = next(req for req in requests if req.url.path == "/torrents")
    assert f'name="name"\r\n\r\n{expected}'.encode() in draft.content
    publish = next(req for req in requests if req.url.path == "/torrents/73")
    assert parse_qs(publish.content.decode())["name"] == [expected]
    assert {path.name for path in job.glob("*.json")} == {"screenshot_manifest.json"}


@pytest.mark.asyncio
async def test_animez_webui_confirmation_shows_provisional_title_when_prompt_declined(
    native_job: Meta,
    native_tracker: AnimeZTracker,
    native_catalog: dict[str, Any],
    animez_transport: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    _, requests, replies, _ = animez_transport
    del native_catalog["animes"][0]["title_anidb"]
    replies["/search"] = httpx.Response(200, json=native_catalog)
    native_job.trackers = ["ANIMEZ"]
    monkeypatch.setenv(webui_events.GUI_EVENTS_ENV, "1")
    monkeypatch.setenv(webui_events.GUI_EVENT_NONCE_ENV, "animez-declined-test")
    monkeypatch.setattr(webui_events, "_current_item", None)

    def decline(_prompt: str, default: Any = None) -> str:
        raise EOFError

    monkeypatch.setattr("src.manual_input.cli_ui.ask_string", decline)
    monkeypatch.setattr("src.uphelper.cli_ui.read_input", lambda: "no")

    helper = UploadHelper({"DEFAULT": {"sfx_on_prompt": False}, "TRACKERS": {"ANIMEZ": {"announce_url": TEST_ANNOUNCE}}})
    helper.tracker_class_map = {"ANIMEZ": lambda config: native_tracker}

    assert await helper.get_confirmation(native_job) is False
    prefix = webui_events.event_prefix("animez-declined-test")
    events = [json.loads(line[len(prefix) :]) for line in capsys.readouterr().out.splitlines() if line.startswith(prefix)]
    confirm_ctx = next(event["context"] for event in events if event["kind"] == "prompt" and event["action"] == "open" and event["context"].get("kind") == "confirm")
    assert confirm_ctx["release_names"] == {"ANIMEZ": "[Provisional] Example - 00 (2026) [Group]"}
    assert confirm_ctx["payloads"][0]["name"] == "[Provisional] Example - 00 (2026) [Group]"
    assert "payload_notice" not in confirm_ctx
    assert all(request.method == "GET" for request in requests)


@pytest.mark.asyncio
async def test_animez_provisional_preview_fallbacks(
    job: Path, native_job: Meta, native_tracker: AnimeZTracker, native_catalog: dict[str, Any], animez_transport: Any
):
    _, requests, replies, _ = animez_transport
    native_job.year = 2026
    native_job.bit_depth = None  # type: ignore[assignment]

    # Debug mode: visible provisional title with no network requests.
    native_job.debug = True
    debug_preview = await native_tracker.get_payload_preview(native_job)
    assert debug_preview.name == "[Provisional] Example - 00 (2026) [Group]"
    assert not requests
    native_job.debug = False

    # Missing MAL ID: visible provisional title with no network requests.
    native_job.mal_id = 0
    no_mal_preview = await native_tracker.get_payload_preview(native_job)
    assert no_mal_preview.name == "[Provisional] Example - 00 (2026) [Group]"
    assert not requests
    native_job.mal_id = 123

    # Catalog lookup failure: visible provisional title and reason in deferred note.
    replies["/search"] = httpx.Response(200, json={"animes": []})
    miss_preview = await native_tracker.get_payload_preview(native_job)
    assert miss_preview.name == "[Provisional] Example - 00 (2026) [Group]"
    miss_name = miss_preview.find("name")
    assert miss_name is not None and miss_name.kind == "deferred" and "MAL 123" in miss_name.note

    # Ambiguous catalog match while unattended: visible provisional title.
    native_job.unattended = True
    ambiguous = {"animes": [native_catalog["animes"][0], {**native_catalog["animes"][0], "id": 43, "title_anidb": "Alternate"}], "torrents": []}
    replies["/search"] = httpx.Response(200, json=ambiguous)
    ambiguous_preview = await native_tracker.get_payload_preview(native_job)
    assert ambiguous_preview.name == "[Provisional] Example - 00 (2026) [Group]"

    # Rule rejection (finished TV single): visible provisional title with rule note.
    finished = {"animes": [{**native_catalog["animes"][0], "status": "finished"}], "torrents": []}
    replies["/search"] = httpx.Response(200, json=finished)
    finished_preview = await native_tracker.get_payload_preview(native_job)
    assert finished_preview.name == "[Provisional] Example - 00 (2026) [Group]"
    finished_name = finished_preview.find("name")
    assert finished_name is not None and finished_name.kind == "deferred" and "Finished TV" in finished_name.note

    # Missing MediaInfo file during preview: falls back to meta.mediainfo without hiding the title.
    (job / "MEDIAINFO_CLEANPATH.txt").unlink()
    native_job.mediainfo = {
        "media": {
            "track": [
                {"@type": "General", "Format": "Matroska"},
                {"@type": "Video", "Format": "HEVC", "BitDepth": "10"},
                {"@type": "Audio", "Format": "AAC"},
            ]
        }
    }
    replies["/search"] = httpx.Response(200, json=native_catalog)
    no_mi_preview = await native_tracker.get_payload_preview(native_job)
    assert no_mi_preview.name == "Example - 00 (2026) [Group] [HEVC] [10-bit]"
    assert {path.name for path in job.glob("*.json")} == {"screenshot_manifest.json"}


@pytest.mark.asyncio
async def test_animez_complete_pack_title_and_form_agree(
    job: Path, native_job: Meta, native_tracker: AnimeZTracker, native_catalog: dict[str, Any], animez_transport: Any
):
    _, requests, replies, _ = animez_transport
    native_job.tv_pack = True
    native_job.episode = "E01-E02"
    native_catalog["animes"][0].update(status="finished", episode_count=2)
    replies["/search"] = httpx.Response(200, json=native_catalog)
    info = {key: value for key, value in INFO.items() if key != b"length"}
    info[b"name"] = b"Example"
    info[b"files"] = [{b"path": [b"01.mkv"], b"length": 6}, {b"path": [b"02.mkv"], b"length": 6}]
    write(job / "BASE.torrent", info)
    replies["/torrents/73/download"] = httpx.Response(
        200, content=bencodepy.encode({b"announce": TEST_ANNOUNCE.encode(), b"info": {**info, b"source": b"ANIMEZ", b"entropy": 17}})
    )
    preview = await native_tracker.get_payload_preview(native_job)
    assert preview.name == "Example (2026) [Group]"
    assert await native_tracker.upload(native_job)
    publish = next(req for req in requests if req.url.path == "/torrents/73")
    values = parse_qs(publish.content.decode())
    assert values["name"] == [preview.name]
    assert values["collection_type"] == ["complete"]


@pytest.mark.asyncio
async def test_animez_pack_uses_episode_screenshots_when_main_has_fewer_than_six(
    job: Path, native_job: Meta, native_tracker: AnimeZTracker, native_catalog: dict[str, Any], animez_transport: Any
):
    _, requests, replies, _ = animez_transport
    native_job.tv_pack = True
    native_job.episode = "E01-E02"
    native_catalog["animes"][0].update(status="finished", episode_count=2)
    replies["/search"] = httpx.Response(200, json=native_catalog)
    info = {key: value for key, value in INFO.items() if key != b"length"}
    info[b"name"] = b"Example"
    info[b"files"] = [{b"path": [b"01.mkv"], b"length": 6}, {b"path": [b"02.mkv"], b"length": 6}]
    write(job / "BASE.torrent", info)
    replies["/torrents/73/download"] = httpx.Response(
        200, content=bencodepy.encode({b"announce": TEST_ANNOUNCE.encode(), b"info": {**info, b"source": b"ANIMEZ", b"entropy": 17}})
    )

    # Reduce main group to 4 distinct PNGs and add FILE_1, FILE_2, and an unrelated group.
    state = job.parent.parent
    screenshot_manifest.clear_group(state, job.name, "main")
    screens = job / "screenshots"

    def add_group(group: str, colors: list[tuple[int, int, int]]) -> list[Path]:
        paths = []
        for idx, color in enumerate(colors):
            path = screens / f"{group}-{idx}.png"
            Image.new("RGB", (32, 16), color).save(path)
            paths.append(path)
        return screenshot_manifest.register(state, job.name, paths, group)

    main_files = add_group("main", [(i, 1, 0) for i in range(4)])
    file1 = add_group("FILE_1", [(10, 2, 0), (11, 2, 0)])
    file2 = add_group("FILE_2", [(20, 3, 0), (21, 3, 0)])
    ignored = add_group("comparison", [(30, 4, 0), (31, 4, 0)])

    assert await native_tracker.upload(native_job)
    uploaded_names = [
        req.content.split(b'filename="', 1)[1].split(b'"', 1)[0].decode()
        for req in requests
        if req.url.path == "/torrents/73/screenshots"
    ]
    assert len(uploaded_names) == 6
    assert uploaded_names[:4] == [path.name for path in main_files]
    assert uploaded_names[4:] == [file1[0].name, file2[0].name]
    assert all(path.name not in uploaded_names for path in ignored)


@pytest.mark.asyncio
async def test_animez_non_pack_tops_up_screenshots_and_validates_before_field_prompts(
    job: Path,
    native_job: Meta,
    native_tracker: AnimeZTracker,
    native_catalog: dict[str, Any],
    animez_transport: Any,
    monkeypatch: pytest.MonkeyPatch,
):
    _, requests, replies, _ = animez_transport
    replies["/search"] = httpx.Response(200, json=native_catalog)
    native_job.subtitle_languages = ["English", "Arabic", "German"]
    state = job.parent.parent
    screenshot_manifest.clear_group(state, job.name, "main")
    screens = job / "screenshots"
    initial = []
    for i in range(4):
        path = screens / f"short-{i}.png"
        Image.new("RGB", (32, 16), (i, 5, 0)).save(path)
        initial.append(path)
    screenshot_manifest.register(state, job.name, initial, "main")

    # Without a video file to capture from, upload fails before loading /upload or prompting for subtitles.
    def fail_ask(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("should not prompt for fields when local screenshots are insufficient")

    monkeypatch.setattr("src.manual_input.cli_ui.ask_string", fail_ask)
    assert not await native_tracker.upload(native_job)
    assert "six distinct" in native_job.tracker_status["ANIMEZ"]["status_message"].lower()
    assert [(req.method, req.url.path) for req in requests] == [("GET", "/search")]

    # With a local video file and edit-form subtitle options, AnimeZ tops up 2 screenshots and resolves all subtitles without prompting.
    video_file = state / "Example.mkv"
    video_file.write_bytes(b"video")
    native_job.video = str(video_file)
    captured_counts: list[int] = []

    async def fake_capture(video: Path, meta: Meta, count: int) -> None:
        assert video == video_file
        captured_counts.append(count)
        extra = []
        for i in range(count):
            path = screens / f"topup-{i}.png"
            Image.new("RGB", (32, 16), (100 + i, 5, 0)).save(path)
            extra.append(path)
        screenshot_manifest.register(state, job.name, extra, "main")

    monkeypatch.setattr(native_tracker, "_capture_screenshots", fake_capture)
    replies["/torrents/73/edit"] = httpx.Response(
        200,
        text="""
        <form action="/torrents/73">
          <input name="_token" value="editor-token">
          <select name="subtitles[]">
            <option value="5">Arabic</option>
            <option value="45">English</option>
            <option value="52">German</option>
          </select>
        </form>""",
    )
    assert await native_tracker.upload(native_job)
    assert captured_counts == [2]
    publish = next(req for req in requests if req.url.path == "/torrents/73")
    assert parse_qs(publish.content.decode())["subtitles[]"] == ["45", "5", "52"]


@pytest.mark.asyncio
async def test_animez_auto_resolves_anidb_main_title_without_prompting(
    job: Path,
    native_job: Meta,
    native_tracker: AnimeZTracker,
    native_catalog: dict[str, Any],
    animez_transport: Any,
    monkeypatch: pytest.MonkeyPatch,
):
    clear_anidb_title_cache()
    _, requests, replies, _ = animez_transport
    del native_catalog["animes"][0]["title_anidb"]
    native_catalog["animes"][0]["title_romaji"] = "Wrong Catalog Alias"
    replies["/search"] = httpx.Response(200, json=native_catalog)

    xml_body = gzip.compress(
        b"""<?xml version="1.0" encoding="UTF-8"?>
        <animetitles>
          <anime aid="15403">
            <title type="official" xml:lang="en">English Alias</title>
            <title type="main" xml:lang="x-jat">Exact AniDB Main Title (2026)</title>
          </anime>
        </animetitles>"""
    )
    external_calls: list[str] = []

    def external_handler(request: httpx.Request) -> httpx.Response:
        external_calls.append(str(request.url))
        if str(request.url).startswith(ARM_IDS_URL):
            assert request.url.params.get("source") == "myanimelist"
            assert request.url.params.get("id") == "123"
            return httpx.Response(200, json={"anidb": 15403})
        if str(request.url) == ANIDB_TITLES_URL:
            assert "Upload-Assistant" in request.headers.get("User-Agent", "")
            return httpx.Response(200, content=xml_body)
        pytest.fail(f"Unexpected external request: {request.url}")

    external_transport = httpx.MockTransport(external_handler)

    async def lookup(meta: Meta, record: Any) -> str:
        async with httpx.AsyncClient(transport=external_transport) as client:
            return await resolve_anidb_main_title(
                mal_id=meta.mal_id,
                anidb_id=record.anidb_id,
                base_dir=meta.base_dir or "",
                config=native_tracker.config,
                client=client,
            )

    def fail_prompt(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("AniDB main title should resolve automatically without prompting")

    monkeypatch.setattr(native_tracker, "_lookup_anidb_main_title", lookup)
    monkeypatch.setattr("src.manual_input.cli_ui.ask_string", fail_prompt)

    preview = await native_tracker.get_payload_preview(native_job)
    assert preview.name == "Exact AniDB Main Title (2026) - 00 [Group]"
    assert preview.find("provisional_name") is None
    assert await native_tracker.upload(native_job)

    # Cached across preview + upload (only 1 ARM call + 1 AniDB dump fetch total).
    assert len(external_calls) == 2
    draft = next(req for req in requests if req.url.path == "/torrents")
    assert f'name="name"\r\n\r\n{preview.name}'.encode() in draft.content
    publish = next(req for req in requests if req.url.path == "/torrents/73")
    assert parse_qs(publish.content.decode())["name"] == [preview.name]
    assert {path.name for path in job.glob("*.json")} == {"screenshot_manifest.json"}

    # Re-reading after clearing memory cache uses the on-disk 24h+ cache without re-fetching AniDB.
    clear_anidb_title_cache()
    native_catalog["animes"][0]["external_ids"]["anidb"] = 15403
    replies["/search"] = httpx.Response(200, json=native_catalog)
    preview_again = await native_tracker.get_payload_preview(native_job)
    assert preview_again.name == "Exact AniDB Main Title (2026) - 00 [Group]"
    assert len(external_calls) == 2


@pytest.mark.asyncio
async def test_anidb_resolver_rejects_ambiguous_arm_and_unsafe_xml(tmp_path: Path):
    clear_anidb_title_cache()
    with pytest.raises(ValueError, match="DTD"):
        parse_anidb_main_titles(b'<!DOCTYPE animetitles [<!ENTITY x "y">]><animetitles/>')

    def ambiguous_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(ARM_IDS_URL):
            return httpx.Response(200, json=[{"anidb": 100}, {"anidb": 200}])
        pytest.fail(f"Should not fetch AniDB titles on ambiguous ARM mapping: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(ambiguous_handler)) as client:
        assert await resolve_anidb_main_title(mal_id=999999, base_dir=tmp_path, client=client) == ""
