"""Offline AnimeZ release review. No tracker login, publish or client operations."""

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import bencodepy
from PIL import Image
from torf import Torrent

from src import screenshot_manifest
from src.meta import Meta
from src.torrent_manifest import TorrentManifest

FORMATS = ("TV", "TV_SHORT", "MOVIE", "SPECIAL", "OVA", "ONA", "MUSIC")
RESOLUTIONS = ("2160p", "1080p", "720p", "576p", "480p")
MAX_TORRENT = 16 * 1024 * 1024
VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".m2ts", ".webm", ".mpg", ".mpeg", ".ogm"}


def _read_torrent(path: Path) -> dict[bytes, Any]:
    with path.open("rb") as handle:
        raw = handle.read(MAX_TORRENT + 1)
    if len(raw) > MAX_TORRENT:
        raise ValueError("Torrent exceeds the local 16 MiB limit")
    try:
        decoded: object = bencodepy.decode(raw)  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
        data = cast(dict[bytes, Any], decoded)
        # Round-tripping excludes ambiguous duplicate keys and ensures the info
        # bytes used for the v1 digest below are identical to the original.
        if not isinstance(decoded, dict) or bencodepy.encode(data) != raw:  # pyright: ignore[reportUnknownMemberType]
            raise ValueError
        Torrent.read_stream(raw, validate=True)
        info = data[b"info"]
        if info.get(b"private") != 1 or b"meta version" in info or b"file tree" in info:
            raise ValueError
        if (b"files" in info) == (b"length" in info):
            raise ValueError
        root = cast(bytes, info[b"name"])
        paths: set[tuple[bytes, ...]] = set()
        for entry in info.get(b"files", [{b"path": [info[b"name"]]}]):
            parts = cast(list[bytes], entry[b"path"])
            if not parts or not isinstance(entry[b"path"], list) or b"p" in entry.get(b"attr", b"") or b"symlink path" in entry:
                raise ValueError
            if tuple(parts) in paths:
                raise ValueError
            paths.add(tuple(parts))
            for part in [root, *parts]:
                if part in (b"", b".", b"..", b".pad") or re.search(rb"[/\\:\x00]", part):
                    raise ValueError
            if Path(parts[-1].decode()).suffix.lower() not in VIDEO_EXTENSIONS:
                raise ValueError
    except Exception:
        # Decoder exceptions may include a personal announce or local paths.
        raise ValueError("Expected a canonical private v1 video torrent without padding, sidecars or unsafe paths") from None
    return data


def verify(base: Path, published: Path, *, source: str | None = None, expected_hash: str | None = None) -> str:
    original = _read_torrent(base)[b"info"]
    final = _read_torrent(published)
    info = final[b"info"]
    try:
        announce = cast(bytes, final[b"announce"])
        url = urlsplit(announce.decode("ascii"))
        if (
            url.scheme != "https"
            or not url.hostname
            or not (url.hostname == "animez.to" or url.hostname.endswith(".animez.to"))
            or url.username is not None
            or url.port not in (None, 443)
        ):
            raise ValueError
        if final.get(b"announce-list", [[announce]]) != [[announce]] or any(key in final for key in (b"url-list", b"httpseeds", b"nodes")):
            raise ValueError
    except KeyError, AttributeError, ValueError:
        raise ValueError("Expected a single HTTPS AnimeZ announce") from None
    if not isinstance(info.get(b"source"), bytes) or not info[b"source"].strip() or (source is not None and info[b"source"] != source.encode()):
        raise ValueError("Missing or unexpected AnimeZ source tag")
    for key in original.keys() | info.keys():
        if key not in {b"source", b"entropy"} and original.get(key) != info.get(key):
            raise ValueError("Published torrent does not match the selected payload")
    digest = hashlib.sha1(bencodepy.encode(info), usedforsecurity=False).hexdigest()  # pyright: ignore[reportUnknownMemberType]
    if expected_hash is not None and digest != expected_hash.lower():
        raise ValueError("Published info hash differs from the expected site hash")
    return digest


def _screens(job: Path, meta: Meta) -> list[str]:
    directory = (job / "screenshots").resolve(strict=True)
    selected: list[str] = []
    seen: set[bytes] = set()
    for path in screenshot_manifest.files(job.parent.parent, job.name, "main"):
        if path.resolve().parent != directory or path.stat().st_size >= 20_000_000:
            raise ValueError("Invalid screenshot location or file size")
        with Image.open(path) as image:
            if image.format not in {"JPEG", "PNG"} or image.size != (meta.video_width, meta.video_height):
                raise ValueError("Expected a PNG or JPEG matching the video dimensions")
            digest = hashlib.sha256(image.convert("RGB").tobytes()).digest()
        if digest not in seen:
            selected.append(path.name)
            seen.add(digest)
        if len(selected) == 9:
            break
    if len(selected) < 6:
        raise ValueError("Need six distinct full-size main screenshots")
    return selected


def prepare(job: Path, *, anime_id: int, mal_id: int, title: str, year: int, format_name: str, episodes: str | None = None) -> dict[str, Any]:
    """Review one explicitly selected AnimeZ record against a UA job."""
    job = job.resolve(strict=True)
    if job.parent.name != "tmp":
        raise ValueError("Select a release directory under tmp")
    metadata: object = json.loads((job / "meta.json").read_text(encoding="utf-8-sig"))
    if not isinstance(metadata, dict):
        raise ValueError("Expected a UA release metadata object")
    meta = Meta(cast(dict[str, Any], metadata))
    if anime_id <= 0 or mal_id <= 0 or str(meta.mal_id) != str(mal_id):
        raise ValueError("Confirm the AnimeZ record and its matching MAL ID")
    if not title.strip() or not 1000 <= year <= 9999 or format_name not in FORMATS or meta.resolution not in RESOLUTIONS:
        raise ValueError("Check the title, year, anime format and progressive resolution")
    if not meta.audio_languages or not meta.video_width or not meta.video_height:
        raise ValueError("Missing audio languages or video dimensions")
    group = (meta.tag or "").lstrip("-").strip().strip("[]")
    name = title.strip().removesuffix(f" [{group}]").removesuffix(f" ({year})")
    if format_name == "MOVIE":
        if episodes or meta.episode or meta.tv_pack or meta.category == "TV":
            raise ValueError("Movie selection conflicts with episodic metadata")
    else:
        if meta.category == "MOVIE":
            raise ValueError("Episodic selection conflicts with movie metadata")
        pattern = re.compile(r"E?(\d+)(?:-E?(\d+))?", re.I)
        match = pattern.fullmatch(episodes or str(meta.episode))
        if not match or bool(match[2]) != bool(meta.tv_pack):
            raise ValueError("Supply a range for a pack or a single episode number")
        start = int(match[1])
        if episodes and meta.episode:
            recorded = pattern.fullmatch(str(meta.episode))
            if not recorded or (int(recorded[1]), int(recorded[2] or 0)) != (start, int(match[2] or 0)):
                raise ValueError("Episode selection conflicts with the release")
        if meta.tv_pack:
            end = int(match[2])
            if end <= start:
                raise ValueError("Episode range must be increasing")
            if meta.season:
                season = int(str(meta.season).upper().removeprefix("S"))
                if season != 1:
                    name += f" (Season {season:02d})"
            name += f" - {start:02d}-{end:02d}"
        else:
            name += f" - {start:02d}"
    name += f" ({year})" + (f" [{group}]" if group else "")
    report = job / "MEDIAINFO_CLEANPATH.txt"
    sections = report.read_text(encoding="utf-8-sig").splitlines()
    if not all(any(line.strip().split(" #")[0] == label for line in sections) for label in ("General", "Video", "Audio")):
        raise ValueError("Expected English MediaInfo with General, Video and Audio sections")
    manifest = TorrentManifest(job.parent.parent, job.name)
    torrent = manifest.selected_path("ANIMEZ") or manifest.default_path(promote=False)
    if torrent is None:
        if manifest.path.exists():
            raise ValueError("No usable base torrent in release manifest")
        torrent = job / "BASE.torrent"
    _read_torrent(torrent)
    return {
        "anime_id": anime_id,
        "mal_id": mal_id,
        "name": name,
        "format": format_name,
        "resolution": meta.resolution,
        "ua_source": meta.source,
        "ua_type": meta.type,
        "audio": meta.audio_languages,
        "subtitles": meta.subtitle_languages or None,
        "media_info": report.name,
        "base": torrent.relative_to(job).as_posix(),
        "screenshots": _screens(job, meta),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True, dest="command")
    preview = commands.add_parser("prepare", help="Preview a manually selected AnimeZ record")
    preview.add_argument("job", type=Path)
    for flag in ("anime-id", "mal-id", "year"):
        preview.add_argument("--" + flag, type=int, required=True)
    preview.add_argument("--title", required=True)
    preview.add_argument("--format", dest="format_name", choices=FORMATS, required=True)
    preview.add_argument("--episodes")
    check = commands.add_parser("verify", help="Compare a downloaded AnimeZ torrent with the UA base")
    check.add_argument("base", type=Path)
    check.add_argument("published", type=Path)
    check.add_argument("--source")
    check.add_argument("--expected-hash")
    args = vars(parser.parse_args())
    try:
        if args.pop("command") == "prepare":
            print(json.dumps(prepare(**args), indent=2))
        else:
            print("Matching payload. Published v1 info hash:", verify(**args))
    except (ValueError, OSError, Image.DecompressionBombError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
