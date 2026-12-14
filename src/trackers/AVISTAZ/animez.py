"""Unregistered AnimeZ web adapter for the ExoticaZ-style draft workflow."""

import re
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import NotRequired, TypedDict, cast
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from src.trackers.animez import MAX_TORRENT, make_candidate, prepare, verify_candidate

ORIGIN = "https://animez.to"


class AnimeZSelection(TypedDict):
    anime_id: int
    mal_id: int
    title: str
    year: int
    format_name: str
    episodes: NotRequired[str | None]
    complete: NotRequired[bool]
    airing: NotRequired[str | None]
    specials: NotRequired[bool]
    extras: NotRequired[bool]


@dataclass(frozen=True)
class AnimeZFormValues:
    # These are values from the AnimeZ form, which can differ from the preview labels.
    resolution: str
    rip_type: str
    collection_type: str
    languages: tuple[int, ...]
    subtitles: tuple[int, ...]
    description: str = ""
    anonymous: bool = False


@dataclass(frozen=True)
class AnimeZUpload:
    torrent_id: int
    torrent: Path
    info_hash: str


class AnimeZUploadError(RuntimeError):
    def __init__(self, message: str, torrent_id: int | None = None) -> None:
        self.torrent_id = torrent_id
        super().__init__(f"{message} (AnimeZ torrent {torrent_id})" if torrent_id is not None else message)


def _site_path(location: str) -> str:
    try:
        url = urlsplit(urljoin(ORIGIN, location))
    except ValueError:
        return ""
    return url.path if url.scheme == "https" and url.netloc == "animez.to" else ""


def _json_object(response: httpx.Response) -> dict[str, object]:
    try:
        data = response.json()
    except ValueError:
        return {}
    return cast(dict[str, object], data) if isinstance(data, dict) else {}


class AnimeZ:
    """Run an explicitly reviewed job with an injected session and no client handoff."""

    def __init__(self, session: httpx.AsyncClient) -> None:
        self.session = session

    async def _csrf_token(self) -> str:
        try:
            response = await self.session.get(f"{ORIGIN}/upload", follow_redirects=False)
        except httpx.RequestError:
            raise AnimeZUploadError("Could not load the AnimeZ upload form") from None
        if response.status_code != 200:
            raise AnimeZUploadError("AnimeZ did not return an upload form for this session")
        page = BeautifulSoup(response.text, "html.parser")
        for form in page.find_all("form", action=True):
            action = form.get("action")
            if not isinstance(action, str) or _site_path(action) != "/torrents" or form.select_one('input[type="file"][name="torrent"]') is None:
                continue
            hidden = form.select_one('input[name="_token"]')
            meta = page.select_one('meta[name="csrf-token"]')
            token = (hidden.get("value") if hidden else None) or (meta.get("content") if meta else None)
            if isinstance(token, str) and token.strip():
                return token.strip()
        raise AnimeZUploadError("AnimeZ did not return the expected upload form and CSRF token")

    async def _create_draft(self, data: dict[str, str], torrent: bytes) -> int:
        try:
            response = await self.session.post(
                f"{ORIGIN}/torrents",
                data=data,
                files={"torrent": ("upload.torrent", torrent, "application/x-bittorrent")},
                headers={"Referer": f"{ORIGIN}/upload"},
                follow_redirects=False,
            )
        except httpx.RequestError:
            raise AnimeZUploadError("AnimeZ draft status is unknown. Check drafts before retrying") from None
        match = re.fullmatch(r"/torrents/([1-9][0-9]*)/edit/?", _site_path(response.headers.get("location", "")))
        if response.status_code not in {302, 303} or match is None:
            raise AnimeZUploadError("AnimeZ did not confirm a draft. Check drafts before retrying")
        return int(match[1])

    async def _attach_screenshots(self, torrent_id: int, token: str, screenshots: list[tuple[str, bytes, str]]) -> None:
        url = f"{ORIGIN}/torrents/{torrent_id}"
        headers = {
            "Accept": "application/json",
            "Origin": ORIGIN,
            "Referer": f"{url}/edit",
            "X-Requested-With": "XMLHttpRequest",
            "X-CSRF-Token": token,
        }
        attached: set[str] = set()
        for screenshot in screenshots:
            try:
                response = await self.session.post(f"{url}/screenshots", files={"screenshot": screenshot}, headers=headers, follow_redirects=False)
            except httpx.RequestError:
                raise AnimeZUploadError("AnimeZ screenshot status is unknown. Check the draft before retrying", torrent_id) from None
            payload = _json_object(response)
            image = payload.get("image")
            image_id = cast(dict[str, object], image).get("id") if isinstance(image, dict) else None
            if (
                not response.is_success
                or payload.get("success") is not True
                or not isinstance(image_id, (str, int))
                or isinstance(image_id, bool)
                or not str(image_id).strip()
                or str(image_id) in attached
            ):
                raise AnimeZUploadError("AnimeZ did not confirm a distinct screenshot attachment", torrent_id)
            attached.add(str(image_id))

    async def _publish(self, torrent_id: int, data: dict[str, str | list[str]]) -> None:
        url = f"{ORIGIN}/torrents/{torrent_id}"
        try:
            response = await self.session.post(url, data=data, headers={"Referer": f"{url}/edit"}, follow_redirects=False)
        except httpx.RequestError:
            raise AnimeZUploadError("AnimeZ publish status is unknown. Check the torrent before retrying", torrent_id) from None
        target = response.headers.get("location", "") if response.status_code in {302, 303} else ""
        if response.is_success:
            payload = _json_object(response)
            location = payload.get("url") or payload.get("torrent_url")
            if payload.get("success") is True and isinstance(location, str):
                target = location
        if not re.fullmatch(rf"/torrents/{torrent_id}(?:-[^/]+)?/?", _site_path(target)):
            raise AnimeZUploadError("AnimeZ did not confirm publication", torrent_id)

    async def _download(self, torrent_id: int, candidate: bytes, output: Path) -> AnimeZUpload:
        path: Path | None = None
        try:
            url = f"{ORIGIN}/torrents/{torrent_id}/download"
            async with self.session.stream("GET", url, follow_redirects=False) as response:
                if response.status_code != 200:
                    raise AnimeZUploadError("AnimeZ published the release but did not return the finalized torrent", torrent_id)
                with NamedTemporaryFile(dir=output.parent, prefix=".animez-", suffix=".torrent", delete=False) as file:
                    path = Path(file.name)
                    async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                        if file.tell() + len(chunk) > MAX_TORRENT:
                            raise AnimeZUploadError("AnimeZ published the release but the downloaded torrent exceeds 16 MiB", torrent_id)
                        file.write(chunk)

            info_hash = verify_candidate(candidate, path)
            path.replace(output)
            return AnimeZUpload(torrent_id, output, info_hash)
        except httpx.RequestError, OSError, ValueError:
            raise AnimeZUploadError("AnimeZ published the release but its finalized torrent could not be saved and verified", torrent_id) from None
        finally:
            if path is not None:
                with suppress(OSError):
                    path.unlink(missing_ok=True)

    async def upload(self, job: Path, selection: AnimeZSelection, fields: AnimeZFormValues, *, announce: str) -> AnimeZUpload:
        """Submit a reviewed job once and save its verified site torrent."""
        if not all(value.strip() for value in (fields.resolution, fields.rip_type, fields.collection_type)):
            raise ValueError("Supply the AnimeZ form values for resolution, rip type and collection")
        if not fields.languages or any(type(value) is not int or value < 1 for value in (*fields.languages, *fields.subtitles)):
            raise ValueError("Supply the AnimeZ form IDs for audio and subtitle languages")

        job = job.resolve(strict=True)
        review = prepare(job, **selection)
        base = job / review["base"]
        output = job / "[ANIMEZ].torrent"
        if base.resolve() == output.resolve():
            raise ValueError("Select a base torrent distinct from the finalized AnimeZ torrent")
        torrent = make_candidate(base, announce)
        screenshots: list[tuple[str, bytes, str]] = []
        for name in review["screenshots"]:
            path = job / "screenshots" / name
            content_type = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
            screenshots.append((name, path.read_bytes(), content_type))
        media_info = (job / review["media_info"]).read_text(encoding="utf-8-sig")

        token = await self._csrf_token()
        draft: dict[str, str] = {"_token": token, "anime_id": str(selection["anime_id"]), "name": review["name"], "format": review["format"], "media_info": media_info}
        torrent_id = await self._create_draft(draft, torrent)
        await self._attach_screenshots(torrent_id, token, screenshots)

        publish: dict[str, str | list[str]] = {
            **draft,
            "_method": "PATCH",
            "is_draft": "0",
            "resolution": fields.resolution,
            "rip_type": fields.rip_type,
            "collection_type": fields.collection_type,
            "languages[]": [str(value) for value in fields.languages],
            "subtitles[]": [str(value) for value in fields.subtitles],
            "description": fields.description,
            "is_anonymous": "1" if fields.anonymous else "0",
        }
        await self._publish(torrent_id, publish)
        return await self._download(torrent_id, torrent, output)
