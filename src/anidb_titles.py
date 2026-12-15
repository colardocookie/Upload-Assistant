"""Resolve exact AniDB main titles via ARM ID mapping and AniDB's daily title dump."""

from __future__ import annotations

import asyncio
import gzip
import io
import json
import os
import time
import xml.etree.ElementTree as ET
from contextlib import suppress
from pathlib import Path
from typing import Any, cast

import httpx

from src.console import logger
from src.metadata_cache import cache_for, is_cache_miss

ARM_IDS_URL = "https://arm.haglund.dev/api/v2/ids"
ANIDB_TITLES_URL = "https://anidb.net/api/anime-titles.xml.gz"
ANIDB_USER_AGENT = "Upload-Assistant/1.0 (+https://github.com/wastaken7/Upload-Assistant)"
ANIDB_MIN_TTL_SECONDS = 24 * 3600
ANIDB_DEFAULT_TTL_SECONDS = 7 * 24 * 3600
ANIDB_FAILURE_COOLDOWN_SECONDS = 3600
_MAX_TITLES_XML_BYTES = 32 * 1024 * 1024

_LOCKS: dict[Path, asyncio.Lock] = {}
_MEMORY_TITLES: dict[Path, tuple[float, dict[str, str]]] = {}
_FAILURE_UNTIL: dict[Path, float] = {}


def clear_anidb_title_cache() -> None:
    """Clear in-process AniDB title cache state (for tests)."""
    _MEMORY_TITLES.clear()
    _FAILURE_UNTIL.clear()


def _positive_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value if value > 0 else 0
    if isinstance(value, str) and value.isdigit():
        parsed = int(value)
        return parsed if parsed > 0 else 0
    return 0


def _extract_anidb_id(payload: object) -> int:
    if isinstance(payload, dict):
        return _positive_int(cast(dict[str, Any], payload).get("anidb"))
    if isinstance(payload, list):
        found = {
            aid
            for item in cast(list[object], payload)
            if isinstance(item, dict) and (aid := _positive_int(cast(dict[str, Any], item).get("anidb"))) > 0
        }
        return next(iter(found)) if len(found) == 1 else 0
    return 0


def parse_anidb_main_titles(raw: bytes) -> dict[str, str]:
    """Parse AniDB's anime-titles.xml(.gz) dump into {aid: main_title}."""
    if not raw:
        raise ValueError("Empty AniDB title dump")
    if raw[:2] == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
            xml_bytes = stream.read(_MAX_TITLES_XML_BYTES + 1)
    else:
        xml_bytes = raw
    if len(xml_bytes) > _MAX_TITLES_XML_BYTES:
        raise ValueError("AniDB title dump exceeds maximum supported size")
    head = xml_bytes[:4096].upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in head:
        raise ValueError("Refusing XML with DTD or entity declarations")

    titles: dict[str, str] = {}
    current_aid = ""
    current_main = ""
    for event, elem in ET.iterparse(io.BytesIO(xml_bytes), events=("start", "end")):
        tag = elem.tag.rsplit("}", 1)[-1]
        if event == "start" and tag == "anime":
            aid = _positive_int(elem.attrib.get("aid"))
            current_aid = str(aid) if aid > 0 else ""
            current_main = ""
        elif event == "end" and tag == "title":
            if current_aid and not current_main and elem.attrib.get("type") == "main":
                text = (elem.text or "").strip()
                if text:
                    current_main = text
            elem.clear()
        elif event == "end" and tag == "anime":
            if current_aid and current_main:
                titles[current_aid] = current_main
            current_aid = ""
            current_main = ""
            elem.clear()
    return titles


def _titles_cache_path(base_dir: str | Path, config: dict[str, Any] | None) -> tuple[Path, int]:
    cache = cache_for(base_dir, config)
    ttl_seconds = max(ANIDB_MIN_TTL_SECONDS, cache.ttl("anidb", "anime_titles") or ANIDB_DEFAULT_TTL_SECONDS)
    return (cache.root / "anidb" / "anime_titles_main.json").resolve(), ttl_seconds


def _read_disk_titles(path: Path) -> tuple[float, dict[str, str]] | None:
    try:
        data: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    obj = cast(dict[str, Any], data)
    expires_at = obj.get("expires_at")
    titles = obj.get("titles")
    if not isinstance(expires_at, (int, float)) or not isinstance(titles, dict):
        return None
    parsed = {str(k): str(v) for k, v in cast(dict[Any, Any], titles).items() if isinstance(k, str) and isinstance(v, str) and v}
    return float(expires_at), parsed


def _write_disk_titles(path: Path, fetched_at: float, expires_at: float, titles: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f".tmp.{os.getpid()}")
    payload = {"version": 1, "fetched_at": fetched_at, "expires_at": expires_at, "titles": titles}
    temporary.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    temporary.replace(path)


async def _load_anidb_titles(
    base_dir: str | Path,
    config: dict[str, Any] | None = None,
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, str]:
    path, ttl_seconds = _titles_cache_path(base_dir, config)
    now = time.time()
    cached = _MEMORY_TITLES.get(path)
    if cached is not None and cached[0] >= now:
        return cached[1]

    lock = _LOCKS.setdefault(path, asyncio.Lock())
    async with lock:
        now = time.time()
        cached = _MEMORY_TITLES.get(path)
        if cached is not None and cached[0] >= now:
            return cached[1]

        stale_titles: dict[str, str] = {}
        disk = await asyncio.to_thread(_read_disk_titles, path)
        if disk is not None:
            disk_expires, disk_titles = disk
            if disk_expires >= now and disk_titles:
                _MEMORY_TITLES[path] = (disk_expires, disk_titles)
                return disk_titles
            stale_titles = disk_titles

        if _FAILURE_UNTIL.get(path, 0.0) >= now:
            return stale_titles

        try:
            if client is not None:
                response = await client.get(ANIDB_TITLES_URL, headers={"User-Agent": ANIDB_USER_AGENT}, follow_redirects=True)
            else:
                async with httpx.AsyncClient(timeout=30.0) as owned:
                    response = await owned.get(ANIDB_TITLES_URL, headers={"User-Agent": ANIDB_USER_AGENT}, follow_redirects=True)
            response.raise_for_status()
            titles = await asyncio.to_thread(parse_anidb_main_titles, response.content)
            if not titles:
                raise ValueError("AniDB title dump contained no main titles")
        except (httpx.HTTPError, OSError, ET.ParseError, ValueError) as exc:
            logger.debug(f"ANIMEZ: AniDB title dump unavailable: {exc}", extra={"markup": False})
            _FAILURE_UNTIL[path] = now + ANIDB_FAILURE_COOLDOWN_SECONDS
            return stale_titles

        expires_at = now + ttl_seconds
        _MEMORY_TITLES[path] = (expires_at, titles)
        _FAILURE_UNTIL.pop(path, None)
        with suppress(OSError):
            await asyncio.to_thread(_write_disk_titles, path, now, expires_at, titles)
        return titles


async def anidb_id_for_mal(
    mal_id: int,
    base_dir: str | Path,
    config: dict[str, Any] | None = None,
    *,
    client: httpx.AsyncClient | None = None,
) -> int:
    """Look up an unambiguous AniDB ID for a MyAnimeList ID via ARM."""
    if mal_id <= 0:
        return 0
    cache = cache_for(base_dir, config)
    key = str(mal_id)
    cached = await cache.get("arm", "mal_to_anidb", key)
    if not is_cache_miss(cached):
        return _positive_int(cached)

    try:
        if client is not None:
            response = await client.get(ARM_IDS_URL, params={"source": "myanimelist", "id": mal_id, "include": "anidb"})
        else:
            async with httpx.AsyncClient(timeout=10.0) as owned:
                response = await owned.get(ARM_IDS_URL, params={"source": "myanimelist", "id": mal_id, "include": "anidb"})
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.debug(f"ANIMEZ: ARM MAL->AniDB lookup unavailable for MAL {mal_id}: {exc}", extra={"markup": False})
        return 0

    anidb_id = _extract_anidb_id(payload)
    await cache.set("arm", "mal_to_anidb", key, anidb_id, negative=anidb_id <= 0)
    return anidb_id


async def anidb_main_title(
    anidb_id: int,
    base_dir: str | Path,
    config: dict[str, Any] | None = None,
    *,
    client: httpx.AsyncClient | None = None,
) -> str:
    """Return the exact AniDB main title for an AniDB ID, or '' if unavailable."""
    if anidb_id <= 0:
        return ""
    titles = await _load_anidb_titles(base_dir, config, client=client)
    return titles.get(str(anidb_id), "")


async def resolve_anidb_main_title(
    *,
    mal_id: int,
    anidb_id: int = 0,
    base_dir: str | Path = "",
    config: dict[str, Any] | None = None,
    client: httpx.AsyncClient | None = None,
) -> str:
    """Resolve the exact AniDB main title from an AniDB ID or MyAnimeList ID."""
    aid = anidb_id if anidb_id > 0 else await anidb_id_for_mal(mal_id, base_dir, config, client=client)
    if aid <= 0:
        return ""
    return await anidb_main_title(aid, base_dir, config, client=client)
