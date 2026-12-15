"""Offline AnimeZ release review. No tracker login, publish or client operations."""

import argparse
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import bencodepy
from PIL import Image
from torf import Torrent

from src import screenshot_manifest
from src.meta import Meta
from src.slot_rules.profile import H264, H265, MPEG2, VC1, bitrate_kbps, codec_from_text, language_code, parse_mediainfo_text
from src.torrent_manifest import TorrentManifest

FORMATS = ("TV", "TV_SHORT", "MOVIE", "SPECIAL", "OVA", "ONA", "MUSIC")
RESOLUTIONS = ("2160p", "1080p", "720p", "576p", "480p")
MAX_TORRENT = 16 * 1024 * 1024
VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".ogg", ".ogm"}


def _read_torrent(path: Path) -> dict[bytes, Any]:
    with path.open("rb") as handle:
        return _decode_torrent(handle.read(MAX_TORRENT + 1))


def _decode_torrent(raw: bytes) -> dict[bytes, Any]:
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


def animez_announce(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        return (
            not re.search(r"[\s\\]", url)
            and parsed.scheme == "https"
            and (host == "animez.to" or host.endswith(".animez.to"))
            and parsed.username is None
            and parsed.port in (None, 443)
            and not parsed.fragment
        )
    except ValueError:
        return False


def make_candidate(base: Path, announce: str) -> bytes:
    if not animez_announce(announce):
        raise ValueError("Expected a personal HTTPS AnimeZ announce")
    url = urlsplit(announce)
    if url.path.rstrip("/") in {"", "/announce"} and not url.query:
        raise ValueError("Expected a personal HTTPS AnimeZ announce")
    info = _read_torrent(base)[b"info"]
    info.pop(b"source", None)
    info.pop(b"entropy", None)
    try:
        return bencodepy.encode({b"announce": announce.encode("ascii"), b"info": info})  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    except UnicodeEncodeError:
        raise ValueError("Expected a personal HTTPS AnimeZ announce") from None


def verify(base: Path, published: Path, *, source: str | None = None, expected_hash: str | None = None) -> str:
    return _verify_payload(_read_torrent(base)[b"info"], published, source=source, expected_hash=expected_hash)


def verify_candidate(candidate: bytes, published: Path) -> str:
    """Compare with the submitted bytes and require the site's entropy field."""
    return _verify_payload(_decode_torrent(candidate)[b"info"], published, require_entropy=True)


def _verify_payload(original: dict[bytes, Any], published: Path, *, source: str | None = None, expected_hash: str | None = None, require_entropy: bool = False) -> str:
    final = _read_torrent(published)
    info = final[b"info"]
    try:
        announce = cast(bytes, final[b"announce"])
        if not animez_announce(announce.decode("ascii")):
            raise ValueError
        if final.get(b"announce-list", [[announce]]) != [[announce]] or any(key in final for key in (b"url-list", b"httpseeds", b"nodes")):
            raise ValueError
    except KeyError, AttributeError, ValueError:
        raise ValueError("Expected a single HTTPS AnimeZ announce") from None
    if not isinstance(info.get(b"source"), bytes) or not info[b"source"].strip() or (source is not None and info[b"source"] != source.encode()):
        raise ValueError("Missing or unexpected AnimeZ source tag")
    if require_entropy and b"entropy" not in info:
        raise ValueError("Missing the finalized AnimeZ entropy field")
    for key in original.keys() | info.keys():
        if key not in {b"source", b"entropy"} and original.get(key) != info.get(key):
            raise ValueError("Published torrent does not match the selected payload")
    digest = hashlib.sha1(bencodepy.encode(info), usedforsecurity=False).hexdigest()  # pyright: ignore[reportUnknownMemberType]
    if expected_hash is not None and digest != expected_hash.lower():
        raise ValueError("Published info hash differs from the expected site hash")
    return digest


def _validate_screen(path: Path, directory: Path, meta: Meta) -> bytes:
    if path.resolve().parent != directory or path.stat().st_size >= 20_000_000:
        raise ValueError("Invalid screenshot location or file size")
    with Image.open(path) as image:
        if image.format not in {"JPEG", "PNG"} or image.size != (meta.video_width, meta.video_height):
            raise ValueError("Expected a PNG or JPEG matching the video dimensions")
        return hashlib.sha256(image.convert("RGB").tobytes()).digest()


def _pack_episode_screens(job: Path) -> list[Path]:
    grouped: dict[int, list[Path]] = {}
    for path, entry in screenshot_manifest.entries(job.parent.parent, job.name):
        group = entry.get("group")
        if not isinstance(group, str):
            continue
        match = re.fullmatch(r"FILE_(\d+)", group)
        if match:
            grouped.setdefault(int(match[1]), []).append(path)
    if not grouped:
        return []
    ordered = [grouped[index] for index in sorted(grouped)]
    interleaved: list[Path] = []
    max_depth = max(len(paths) for paths in ordered)
    for slot in range(max_depth):
        for paths in ordered:
            if slot < len(paths):
                interleaved.append(paths[slot])
    return interleaved


def _screens(job: Path, meta: Meta) -> list[str]:
    directory = (job / "screenshots").resolve(strict=True)
    selected: list[str] = []
    seen: set[bytes] = set()
    for path in screenshot_manifest.files(job.parent.parent, job.name, "main"):
        digest = _validate_screen(path, directory, meta)
        if digest not in seen:
            selected.append(path.name)
            seen.add(digest)
        if len(selected) == 9:
            break
    if meta.tv_pack and len(selected) < 6:
        for path in _pack_episode_screens(job):
            try:
                digest = _validate_screen(path, directory, meta)
            except (OSError, ValueError):
                continue
            if digest not in seen:
                selected.append(path.name)
                seen.add(digest)
            if len(selected) == 6:
                break
    if len(selected) < 6:
        raise ValueError("Need six distinct full-size main screenshots")
    return selected


def _language_tags(meta: Meta, text_languages: list[str | None], checks: list[str]) -> list[str]:
    def codes(values: list[str] | str | None) -> set[str | None]:
        items = [values] if isinstance(values, str) else values or []
        return {language_code(part.strip()) for item in items for part in item.split(",")}

    audio = codes(meta.audio_languages)
    subs = codes(meta.subtitle_languages) | {language_code(value) for value in text_languages}
    if meta.hardcoded_subs:
        subs.add(language_code(meta.hardcoded_subs_language))
        checks.append("Confirm hardsub eligibility and show hardsubs in screenshots.")
    original = language_code(meta.original_language)
    tags: list[str] = []
    if None in audio or not audio:
        checks.append("Confirm unidentified audio languages before choosing tags.")
        return tags
    if audio == {"en"}:
        tags.append("English Dubbed")
    elif len(audio) > 1:
        if not original:
            checks.append("Confirm the original audio language for Dual or Multi Audio.")
        elif original not in audio:
            raise ValueError("Multiple audio tracks require the original language")
        else:
            tags.append("Dual Audio" if audio == {original, "en"} else "Multi Audio")
    if "en" not in audio and "en" not in subs:
        if None in subs or (not subs and meta.subtitle_languages is None):
            checks.append("Confirm subtitle languages and RAW eligibility. Check for subtitled releases first.")
        else:
            tags.append("RAW")
    return tags


def _mediainfo_sections_from_meta(meta: Meta) -> list[tuple[str, dict[str, str]]]:
    media = meta.mediainfo.get("media") if isinstance(meta.mediainfo, dict) else None
    tracks = media.get("track") if isinstance(media, dict) else None
    if not isinstance(tracks, list):
        return []
    sections: list[tuple[str, dict[str, str]]] = []
    for item in cast(list[Any], tracks):
        if not isinstance(item, dict):
            continue
        track = cast(dict[str, Any], item)
        kind = str(track.get("@type") or "").strip().lower()
        if not kind:
            continue
        fields: dict[str, str] = {}
        for source, target in (
            ("Format", "format"),
            ("Format_Version", "format version"),
            ("Format_Profile", "format profile"),
            ("BitDepth", "bit depth"),
            ("BitRate", "bit rate"),
            ("HDR_Format", "hdr format"),
            ("Language", "language"),
        ):
            value = track.get(source)
            if isinstance(value, (str, int, float)) and str(value).strip():
                fields[target] = str(value).strip()
        sections.append((kind, fields))
    return sections


def _media_tags(meta: Meta, report: Path | None, checks: list[str], *, require_report: bool = True) -> list[str]:
    if report is not None and (require_report or report.is_file()):
        sections = parse_mediainfo_text(report.read_text(encoding="utf-8-sig"))
    else:
        sections = _mediainfo_sections_from_meta(meta)
    videos = [fields for kind, fields in sections if kind == "video"]
    tracks = [fields for kind, fields in sections if kind == "audio"]
    if not videos or not tracks or not any(kind == "general" for kind, _ in sections):
        if require_report:
            raise ValueError("Expected English MediaInfo with General, Video and Audio sections")
        video = videos[0] if videos else {}
        tags = _language_tags(meta, [fields.get("language") for kind, fields in sections if kind == "text"], checks)
        raw_codec = video.get("format") or meta.video_codec or meta.video_encode or ""
        codec = codec_from_text(raw_codec)
        depth = re.sub(r"[\s-]*bits?$", "", str(video.get("bit depth") or meta.bit_depth or "").lower())
        hdr = f"{meta.hdr or ''} {video.get('hdr format', '')}".upper()
        if "HDR10+" in hdr:
            tags.append("HDR10+")
        elif "HDR10" in hdr:
            tags.append("HDR10")
        if codec == H265:
            tags.append("HEVC")
        if depth == "10":
            tags.append("10-bit")
        return tags
    video = videos[0]
    raw_codec = video.get("format") or meta.video_codec or meta.video_encode
    if raw_codec == "MPEG Video" and "2" in video.get("format version", ""):
        raw_codec = "MPEG-2"
    codec = codec_from_text(raw_codec)
    if not raw_codec:
        checks.append("Confirm the video codec.")
    elif codec in {MPEG2, VC1}:
        if not (codec == MPEG2 and meta.type == "HDTV"):
            checks.append("Verify the original disc codec qualifies for the MPEG-2 or VC-1 exception.")
            if "bluray" not in re.sub(r"[^a-z]", "", (meta.source or "").lower()):
                raise ValueError("Expected original BluRay video or an MPEG-2 HDTV recording")
    elif codec not in {H264, H265}:
        raise ValueError("Unsupported AnimeZ video codec")
    depth = re.sub(r"[\s-]*bits?$", "", str(video.get("bit depth") or meta.bit_depth or "").lower())
    if depth in {"", "0"}:
        checks.append("Confirm 8-bit or 10-bit video.")
    elif depth not in {"8", "10"}:
        raise ValueError("AnimeZ requires 8-bit or 10-bit video")
    truehd = ac3 = False
    for track in tracks:
        fmt = track.get("format", "").upper()
        if not fmt:
            checks.append("Confirm audio codecs and AC-3 compatibility for TrueHD.")
        elif fmt == "MPEG AUDIO" and "3" in track.get("format profile", ""):
            fmt = "MP3"
        elif not re.match(r"^(?:AAC|HE-AAC|MP3|AC-?3|E-?AC-?3|DTS|FLAC|L?PCM|WAV|OPUS|MLP FBA|DOLBY TRUEHD|TRUEHD)\b", fmt):
            raise ValueError("Unsupported AnimeZ audio codec")
        ac3 |= fmt in {"AC-3", "AC3"}
        truehd |= "TRUEHD" in fmt or "MLP FBA" in fmt
        rate = bitrate_kbps(track.get("bit rate"))
        if rate is not None and rate < 128 and meta.type not in {"WEBDL", "WEB-DL"}:
            raise ValueError("Audio below 128 kb/s requires WEB-DL")
    if truehd and not ac3:
        checks.append("Confirm embedded AC-3 compatibility or supply an AC-3 track for TrueHD.")
    if len(tracks) > 1:
        checks.append("Confirm an original-language track and any remux track limits.")
    tags = _language_tags(meta, [fields.get("language") for kind, fields in sections if kind == "text"], checks)
    hdr = f"{meta.hdr or ''} {video.get('hdr format', '')}".upper()
    if "HDR10+" in hdr:
        tags.append("HDR10+")
    elif "HDR10" in hdr:
        tags.append("HDR10")
    if codec == H265:
        tags.append("HEVC")
    if depth == "10":
        tags.append("10-bit")
    return tags


@dataclass(frozen=True)
class AnimeZTitle:
    name: str
    collection: str
    coverage: str | None
    expected_files: int
    checks: list[str]


def review_title(
    meta: Meta,
    report: Path | None,
    *,
    title: str,
    year: int,
    format_name: str,
    episodes: str | None = None,
    complete: bool = False,
    airing: str | None = None,
    specials: bool = False,
    extras: bool = False,
    require_report: bool = True,
) -> AnimeZTitle:
    """Build the same title for the app preview and for submission."""
    checks = [
        "Verify the AniDB main title, one catalog entry, duplicate status and upload rights.",
        "Review credits, adult flag, screenshots, full MediaInfo and seeding requirements.",
    ]
    group = (meta.tag or "").removeprefix("-").strip().strip("[]")
    name = title.strip().removesuffix(f" [{group}]")
    has_year = bool(re.search(r"\([12]\d{3}\)", name))
    collection = "Complete" if complete or format_name == "MOVIE" else "Batch" if meta.tv_pack else "Single"
    if collection == "Complete" and airing == "ongoing":
        raise ValueError("An ongoing entry cannot be Complete")
    if airing == "finished" and collection == "Single" and format_name in {"TV", "TV_SHORT"}:
        raise ValueError("Finished TV requires a full season or series pack")
    coverage = None
    expected_files = 1
    if format_name == "MOVIE":
        if episodes or meta.episode or meta.tv_pack or meta.category == "TV":
            raise ValueError("Movie selection conflicts with episodic metadata")
    elif complete and not meta.tv_pack and not (episodes or meta.episode):
        checks.append("Confirm that this single video covers the entire entry.")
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
            expected_files = end - start + 1
            coverage = f"{start:02d}-{end:02d}"
            if not complete and meta.season and not has_year and not re.search(r"\bSeason\s+\d+\b", name, re.I):
                season_match = re.fullmatch(r"S?(\d+)", str(meta.season).strip(), re.I)
                if season_match and int(season_match[1]) != 1:
                    name += f" (Season {int(season_match[1]):02d})"
            checks.append("Verify all episodes in the season, cour or entire entry, or all available episodes for an ongoing catch-up.")
        else:
            coverage = f"{start:02d}"
            if complete:
                checks.append("Confirm this episode constitutes the entire entry.")
            elif format_name in {"TV", "TV_SHORT"}:
                checks.append("Confirm still airing, upload sequence and group/resolution exclusivity.")
        if not complete:
            name += f" - {coverage}"
    if specials:
        if not meta.tv_pack:
            raise ValueError("Included specials require a series pack")
        checks.append("Confirm specials share the same AniDB ID.")
        name += " + Specials"
    if extras:
        if meta.type != "REMUX" or format_name == "MOVIE":
            raise ValueError("Extras require a remux in this video-only workflow")
        name += " + Extras"
    if not has_year:
        name += f" ({year})"
    tags = _media_tags(meta, report, checks, require_report=require_report)
    if group:
        name += f" [{group}]"
    name += "".join(f" [{tag}]" for tag in tags)
    return AnimeZTitle(name, collection, coverage, expected_files, checks)


def prepare(
    job: Path,
    *,
    anime_id: int,
    mal_id: int,
    title: str,
    year: int,
    format_name: str,
    episodes: str | None = None,
    complete: bool = False,
    airing: str | None = None,
    specials: bool = False,
    extras: bool = False,
    meta: Meta | None = None,
) -> dict[str, Any]:
    """Review one explicitly selected AnimeZ record against a UA job."""
    job = job.resolve(strict=True)
    if job.parent.name != "tmp":
        raise ValueError("Select a release directory under tmp")
    if meta is None:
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
    report = job / "MEDIAINFO_CLEANPATH.txt"
    review = review_title(
        meta,
        report,
        title=title,
        year=year,
        format_name=format_name,
        episodes=episodes,
        complete=complete,
        airing=airing,
        specials=specials,
        extras=extras,
    )
    checks = review.checks
    manifest = TorrentManifest(job.parent.parent, job.name)
    torrent = manifest.selected_path("ANIMEZ") or manifest.default_path(promote=False)
    if torrent is None:
        if manifest.path.exists():
            raise ValueError("No usable base torrent in release manifest")
        torrent = job / "BASE.torrent"
    info = _read_torrent(torrent)[b"info"]
    files = [entry[b"path"][-1] for entry in info[b"files"]] if b"files" in info else [info[b"name"]]
    if format_name == "MOVIE" and len(files) != 1:
        raise ValueError("A movie upload must contain only the movie")
    if review.collection == "Single" and len(files) > 1 and not extras:
        raise ValueError("Single requires one episode")
    if len(files) != review.expected_files and not (extras or specials):
        checks.append(f"Verify coverage manually. Found {len(files)} video files for {review.expected_files} expected episodes.")
    if len(files) == 1 and b"files" in info:
        checks.append("Confirm the single-file folder carries essential information.")
    extensions = {Path(file.decode()).suffix.lower() for file in files}
    if extensions & {".ogg", ".ogm"}:
        checks.append("Verify no better version exists for this OGG/OGM release.")
    if len(extensions) > 1:
        checks.append("Confirm an exception permits mixed containers.")
    return {
        "anime_id": anime_id,
        "mal_id": mal_id,
        "name": review.name,
        "format": format_name,
        "collection": review.collection,
        "episodes": review.coverage,
        "manual_checks": checks,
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
    preview.add_argument("--title", required=True, help="Exact AniDB main title, including any year in it")
    preview.add_argument("--format", dest="format_name", choices=FORMATS, required=True)
    preview.add_argument("--episodes")
    preview.add_argument("--complete", action="store_true", help="The upload covers the entire database entry")
    preview.add_argument("--airing", choices=("ongoing", "finished"))
    preview.add_argument("--specials", action="store_true", help="Includes specials under the same AniDB ID")
    preview.add_argument("--extras", action="store_true", help="Includes eligible remux extras")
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
