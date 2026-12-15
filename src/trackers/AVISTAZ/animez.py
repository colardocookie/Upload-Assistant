"""AnimeZ web adapter for the ExoticaZ-style draft workflow."""

import json
import re
from contextlib import suppress
from dataclasses import dataclass
from http.cookiejar import CookieJar
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, NotRequired, TypedDict, cast
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from src import payload_preview
from src.console import logger
from src.cookie_auth import CookieValidator
from src.exceptions import TrackerRuleError
from src.meta import Meta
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
    episode_start: int | None = None
    episode_end: int | None = None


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


def _failure_detail(response: httpx.Response) -> str:
    errors = _json_object(response).get("errors") if response.status_code == 422 else None
    form_fields = {"anime_id", "format", "name", "media_info", "torrent", "screenshot", "resolution", "rip_type", "collection_type", "languages", "subtitles"}
    rejected = sorted(form_fields.intersection(cast(dict[str, object], errors))) if isinstance(errors, dict) else []
    fields = f", fields: {', '.join(rejected)}" if rejected else ""
    return f"HTTP {response.status_code}{fields}"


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
            raise AnimeZUploadError(f"AnimeZ did not return an upload form for this session ({_failure_detail(response)})")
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
            raise AnimeZUploadError(f"AnimeZ did not confirm a draft ({_failure_detail(response)}). Check drafts before retrying")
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
                raise AnimeZUploadError(f"AnimeZ did not confirm a distinct screenshot attachment ({_failure_detail(response)})", torrent_id)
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
            raise AnimeZUploadError(f"AnimeZ did not confirm publication ({_failure_detail(response)})", torrent_id)

    async def _download(self, torrent_id: int, candidate: bytes, output: Path) -> AnimeZUpload:
        path: Path | None = None
        try:
            url = f"{ORIGIN}/torrents/{torrent_id}/download"
            async with self.session.stream("GET", url, follow_redirects=False) as response:
                if response.status_code != 200:
                    raise AnimeZUploadError(f"AnimeZ published the release but did not return the finalized torrent (HTTP {response.status_code})", torrent_id)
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

    async def upload(self, job: Path, selection: AnimeZSelection, fields: AnimeZFormValues, *, announce: str, meta: Meta | None = None) -> AnimeZUpload:
        """Submit a reviewed job once and save its verified site torrent."""
        if not all(value.strip() for value in (fields.resolution, fields.rip_type, fields.collection_type)):
            raise ValueError("Supply the AnimeZ form values for resolution, rip type and collection")
        if not fields.languages or any(type(value) is not int or value < 1 for value in (*fields.languages, *fields.subtitles)):
            raise ValueError("Supply the AnimeZ form IDs for audio and subtitle languages")

        job = job.resolve(strict=True)
        review = prepare(job, **selection, meta=meta)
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
        if fields.episode_start is not None:
            publish["episode_start"] = str(fields.episode_start)
        if fields.episode_end is not None:
            publish["episode_end"] = str(fields.episode_end)
        await self._publish(torrent_id, publish)
        return await self._download(torrent_id, torrent, output)


class AnimeZTracker:
    """Expose the member web flow through UA's normal tracker dispatcher."""

    tracker = "ANIMEZ"
    display_name = "AnimeZ"
    auth_type = "cookies"
    base_url = ORIGIN
    torrent_url = f"{ORIGIN}/torrents/"
    tracker_urls = ("animez.to", "tracker.animez.to")
    source_flag = "ANIMEZ"
    supported_categories = ("TV", "MOVIE")
    supports_screenshots = True
    optional_setup_keys = ("upload_profile",)
    banned_groups: tuple[str, ...] = ()

    def __init__(self, config: dict[str, Any]) -> None:
        self.settings: dict[str, Any] = config.get("TRACKERS", {}).get(self.tracker, {})
        self.cookie_validator = CookieValidator(config)

    def _session(self, cookies: CookieJar) -> httpx.AsyncClient:
        return httpx.AsyncClient(cookies=cookies, timeout=60)

    def _profile(self, meta: Meta) -> tuple[AnimeZSelection, AnimeZFormValues]:
        configured = self.settings.get("upload_profile")
        path = Path(configured) if configured else Path(meta.base_dir) / "data" / "animez-upload.json"
        try:
            raw: object = json.loads(path.read_text(encoding="utf-8-sig"))
        except OSError, ValueError:
            raise TrackerRuleError("Set up data/animez-upload.json with the reviewed AnimeZ release and form values") from None
        if not isinstance(raw, dict):
            raise TrackerRuleError("The AnimeZ upload profile must be a JSON object")
        profile = cast(dict[str, Any], raw)
        if meta.path is None or profile.get("release") != Path(meta.path).name:
            raise TrackerRuleError("The AnimeZ upload profile does not match this release's file or directory name")
        if profile.get("duplicates_checked") is not True:
            raise TrackerRuleError("Review existing AnimeZ uploads for this release and set duplicates_checked in its upload profile")
        try:
            selection = cast(AnimeZSelection, profile["selection"])
            if not isinstance(selection, dict) or selection["mal_id"] != meta.mal_id or selection["anime_id"] <= 0:
                raise ValueError
            fields = AnimeZFormValues(**profile["fields"])
            if not all(isinstance(value, str) and value.strip() for value in (fields.resolution, fields.rip_type, fields.collection_type)):
                raise ValueError
            if not isinstance(fields.languages, (list, tuple)) or not isinstance(fields.subtitles, (list, tuple)):
                raise ValueError
        except KeyError, TypeError, ValueError:
            raise TrackerRuleError("Check the AnimeZ catalog selection, matching MAL ID, and upload form values in the profile") from None
        return selection, fields

    def get_additional_checks(self, meta: Meta) -> bool:
        self._profile(meta)
        return True

    async def search_existing(self, meta: Meta) -> list[dict[str, str]]:
        # This test build uses the duplicate review recorded in the release profile.
        self._profile(meta)
        return []

    def _preview_name(self, meta: Meta, selection: AnimeZSelection) -> str:
        try:
            return str(prepare(Path(meta.base_dir) / "tmp" / meta.uuid, **selection, meta=meta)["name"])
        except OSError, TypeError, ValueError:
            return meta.name

    async def get_name(self, meta: Meta) -> str:
        try:
            selection, _ = self._profile(meta)
        except TrackerRuleError:
            return meta.name
        return self._preview_name(meta, selection)

    async def get_payload_preview(self, meta: Meta) -> payload_preview.TrackerPreview:
        try:
            selection, fields = self._profile(meta)
        except TrackerRuleError as error:
            return payload_preview.describe(self.tracker, {"profile": error.reason}, name=meta.name)
        values: dict[str, object] = {
            "name": self._preview_name(meta, selection),
            "anime_id": selection["anime_id"],
            "format": selection["format_name"],
            "resolution": fields.resolution,
            "rip_type": fields.rip_type,
            "collection_type": fields.collection_type,
            "languages": fields.languages,
            "subtitles": fields.subtitles,
        }
        return payload_preview.describe(self.tracker, values)

    async def validate_credentials(self, meta: Meta) -> bool:
        if meta.debug:
            return True
        cookies = await self.cookie_validator.load_session_cookies(meta, self.tracker)
        if not cookies:
            return False
        try:
            async with self._session(cookies) as session:
                await AnimeZ(session)._csrf_token()
        except AnimeZUploadError as error:
            logger.info(f"ANIMEZ: {error}", extra={"markup": False})
            meta.tracker_status.setdefault(self.tracker, {})["status_message"] = str(error)
            return False
        return True

    async def upload(self, meta: Meta) -> bool:
        status = meta.tracker_status.setdefault(self.tracker, {})
        job = Path(meta.base_dir) / "tmp" / meta.uuid
        try:
            selection, fields = self._profile(meta)
            if meta.debug:
                review = prepare(job, **selection, meta=meta)
                status["status_message"] = f"Debug mode. Reviewed AnimeZ payload: {review['name']}"
                status["skip_client_injection"] = True
                return True
            announce = self.settings.get("announce_url")
            if not isinstance(announce, str) or not announce:
                raise ValueError("Set the personal AnimeZ announce URL in the tracker configuration")
            cookies = await self.cookie_validator.load_session_cookies(meta, self.tracker)
            if not cookies:
                raise ValueError("Add a valid AnimeZ cookie export under data/cookies/ANIMEZ.txt")
            async with self._session(cookies) as session:
                result = await AnimeZ(session).upload(job, selection, fields, announce=announce, meta=meta)
        except AnimeZUploadError as error:
            if error.torrent_id is not None:
                status["torrent_id"] = error.torrent_id
            status["status_message"] = str(error)
            return False
        except TrackerRuleError as error:
            status["status_message"] = error.reason
            return False
        except (KeyError, OSError, TypeError, ValueError) as error:
            status["status_message"] = str(error) if isinstance(error, ValueError) else "Check the AnimeZ profile and the job's torrent, screenshots, and MediaInfo"
            return False

        status.update(torrent_id=result.torrent_id, status_message=f"AnimeZ published and verified {self.torrent_url}{result.torrent_id}")
        return True
