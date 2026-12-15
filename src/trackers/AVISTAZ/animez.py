"""AnimeZ web adapter for the ExoticaZ-style draft workflow."""

import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from http.cookiejar import CookieJar
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, NotRequired, TypedDict, cast
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup, Tag

from src import payload_preview
from src.console import logger
from src.cookie_auth import CookieValidator
from src.dupe_checking import DupeEntry
from src.exceptions import TrackerRuleError
from src.manual_input import Question, ask, choices_from, parse_answer
from src.meta import Meta
from src.slot_rules.profile import language_code
from src.trackers.animez import FORMATS, MAX_TORRENT, RESOLUTIONS, VIDEO_EXTENSIONS, make_candidate, prepare, review_title, verify_candidate

ORIGIN = "https://animez.to"
LANGUAGE_IDS = {"aa": "2", "en": "45", "ja": "80"}
VIDEO_RIPS = {"WEBDL": "WEB-DL", "WEBRIP": "WEBRip", "HDTV": "HDTV", "SDTV": "SDTV", "DVDRIP": "DVDRip"}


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
    format_value: str | None = None
    languages_key: str = "languages[]"
    subtitles_key: str = "subtitles[]"


@dataclass(frozen=True)
class AnimeZUploadForm:
    token: str = field(repr=False)
    options: dict[str, dict[str, str]]


@dataclass(frozen=True)
class AnimeZRecord:
    id: int
    title: str
    year: int
    format_name: str
    airing: str | None
    main_title: str
    episode_count: int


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


def _json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        return {}
    return cast(dict[str, Any], data) if isinstance(data, dict) else {}


def _failure_detail(response: httpx.Response) -> str:
    errors = _json_object(response).get("errors") if response.status_code == 422 else None
    form_fields = {"anime_id", "format", "name", "media_info", "torrent", "screenshot", "resolution", "rip_type", "collection_type", "languages", "subtitles"}
    rejected = sorted(form_fields.intersection(cast(dict[str, object], errors))) if isinstance(errors, dict) else []
    fields = f", fields: {', '.join(rejected)}" if rejected else ""
    return f"HTTP {response.status_code}{fields}"


def _form_options(form: Tag) -> dict[str, dict[str, str]]:
    options: dict[str, dict[str, str]] = {}
    for select in form.select("select[name]"):
        name = select.get("name")
        if isinstance(name, str):
            choices = {
                value: option.get_text(strip=True)
                for option in select.select("option[value]:not([disabled])")
                if isinstance(value := option.get("value"), str) and value.strip()
            }
            if choices:
                options[name.removesuffix("[]")] = choices
    return options


class AnimeZ:
    """Run an explicitly reviewed job with an injected session and no client handoff."""

    def __init__(self, session: httpx.AsyncClient) -> None:
        self.session = session

    async def upload_form(self) -> AnimeZUploadForm:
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
                return AnimeZUploadForm(token.strip(), _form_options(form))
        raise AnimeZUploadError("AnimeZ did not return the expected upload form and CSRF token")

    async def _edit_form(self, torrent_id: int, previous: AnimeZUploadForm) -> AnimeZUploadForm:
        target = f"/torrents/{torrent_id}"
        try:
            response = await self.session.get(f"{ORIGIN}{target}/edit", follow_redirects=False)
        except httpx.RequestError:
            raise AnimeZUploadError("AnimeZ created a draft but its edit form could not be loaded", torrent_id) from None
        if not response.is_success:
            raise AnimeZUploadError(f"AnimeZ created a draft but did not return its edit form ({_failure_detail(response)})", torrent_id)
        page = BeautifulSoup(response.text, "html.parser")
        for form in page.find_all("form", action=True):
            action = form.get("action")
            if isinstance(action, str) and _site_path(action).rstrip("/") == target:
                hidden = form.select_one('input[name="_token"]')
                token = hidden.get("value") if hidden else None
                return AnimeZUploadForm(token.strip() if isinstance(token, str) and token.strip() else previous.token, previous.options | _form_options(form))
        # Some member views render the editor controls in JavaScript.
        return previous

    async def search(self, title: str) -> dict[str, Any]:
        try:
            response = await self.session.get(
                f"{ORIGIN}/search",
                params={"q": title, "type": "anime"},
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                follow_redirects=False,
            )
        except httpx.RequestError:
            raise AnimeZUploadError("Could not reach AnimeZ catalog search") from None
        payload = _json_object(response)
        if not response.is_success or not isinstance(payload.get("animes"), list):
            raise AnimeZUploadError(f"AnimeZ did not return catalog search results ({_failure_detail(response)})")
        return payload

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

    async def upload(
        self,
        job: Path,
        selection: AnimeZSelection,
        fields: AnimeZFormValues,
        *,
        announce: str,
        meta: Meta | None = None,
        form: AnimeZUploadForm | None = None,
        resolve_fields: Callable[[AnimeZUploadForm], Awaitable[AnimeZFormValues]] | None = None,
    ) -> AnimeZUpload:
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

        form = form or await self.upload_form()
        token = form.token
        draft: dict[str, str] = {
            "_token": token,
            "anime_id": str(selection["anime_id"]),
            "name": review["name"],
            "format": fields.format_value or selection["format_name"],
            "media_info": media_info,
        }
        torrent_id = await self._create_draft(draft, torrent)
        if resolve_fields is not None:
            editor = await self._edit_form(torrent_id, form)
            token = editor.token
            if editor.options != form.options:
                try:
                    fields = await resolve_fields(editor)
                except AnimeZUploadError as error:
                    raise AnimeZUploadError(str(error), torrent_id) from None
        await self._attach_screenshots(torrent_id, token, screenshots)

        publish: dict[str, str | list[str]] = {
            **draft,
            "_token": token,
            "_method": "PATCH",
            "is_draft": "0",
            "format": fields.format_value or selection["format_name"],
            "resolution": fields.resolution,
            "rip_type": fields.rip_type,
            "collection_type": fields.collection_type,
            fields.languages_key: [str(value) for value in fields.languages],
            fields.subtitles_key: [str(value) for value in fields.subtitles],
            "description": fields.description,
            "is_anonymous": "1" if fields.anonymous else "0",
        }
        if fields.episode_start is not None:
            publish["episode_start"] = str(fields.episode_start)
        if fields.episode_end is not None:
            publish["episode_end"] = str(fields.episode_end)
        await self._publish(torrent_id, publish)
        return await self._download(torrent_id, torrent, output)


def _number(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    return int(value) if isinstance(value, str) and re.fullmatch(r"[0-9]{1,12}", value) else 0


def _record(item: dict[str, Any], meta: Meta) -> AnimeZRecord | None:
    ids = item.get("external_ids")
    external = cast(dict[str, Any], ids) if isinstance(ids, dict) else {}
    mal_id = _number(external.get("mal") or external.get("myanimelist") or item.get("mal_id"))
    anime_id = _number(item.get("id"))
    main_title = str(item.get("title_anidb") or item.get("anidb_title") or "").strip()
    title = str(item.get("title_romaji") or item.get("title") or main_title).strip()
    year = _number(item.get("year")) or _number(meta.year)
    format_name = str(item.get("format") or "").strip().upper().replace(" ", "_")
    if mal_id != meta.mal_id or anime_id <= 0 or not title or not 1000 <= year <= 9999 or format_name not in FORMATS:
        return None
    status = str(item.get("status") or "").strip().casefold()
    airing = {"airing": "ongoing", "releasing": "ongoing", "ongoing": "ongoing", "finished": "finished", "completed": "finished"}.get(status)
    episode_count = _number(item.get("episode_count") or item.get("episodes"))
    return AnimeZRecord(anime_id, title, year, format_name, airing, main_title, episode_count)


def _normalized(value: str) -> str:
    return re.sub(r"[\W_]+", "", value.casefold())


def _rip_type(meta: Meta) -> str:
    release = _normalized(meta.type or "").upper()
    source = _normalized(meta.source or "")
    if release in VIDEO_RIPS:
        return VIDEO_RIPS[release]
    if release == "REMUX":
        return "BluRay Remux" if "bluray" in source else "DVD Remux" if "dvd" in source else ""
    if release == "ENCODE":
        if "brrip" in _normalized(meta.name):
            return "BRRip"
        if "bdrip" in _normalized(meta.name):
            return "BDRip"
        return "BluRay" if "bluray" in source else "DVDRip" if "dvd" in source else ""
    return ""


def _episode_coverage(meta: Meta) -> str:
    expected = r"E?\d+-E?\d+" if meta.tv_pack else r"E?\d+"
    if re.fullmatch(expected, meta.episode, re.I):
        return meta.episode
    if not meta.tv_pack:
        return str(meta.episode_int) if meta.episode_int > 0 else ""
    numbers: set[int] = set()
    seasons: set[int] = set()
    for filename in meta.filelist or []:
        path = Path(filename)
        if path.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        match = re.search(r"S(\d+)E(\d+)(?![\dE-])", path.stem, re.I)
        if match:
            seasons.add(int(match[1]))
            number = int(match[2])
        else:
            match = re.search(r"\s-\s(\d+)(?:v\d+)?(?=\s|$)", path.stem, re.I)
            if not match:
                return ""
            number = int(match[1])
        if number in numbers:
            return ""
        numbers.add(number)
    if len(seasons) > 1 or len(numbers) < 2 or max(numbers) - min(numbers) + 1 != len(numbers):
        return ""
    return f"{min(numbers):02d}-{max(numbers):02d}"


def _answer(meta: Meta, key: str) -> Any:
    return meta.answers.get(key, meta.manual_answers.get(key))


def _main_title(meta: Meta, record: AnimeZRecord) -> str:
    title = _answer(meta, "animez.title")
    return title.strip() if isinstance(title, str) and title.strip() else record.main_title


def _flag(meta: Meta, key: str) -> bool:
    answer = _answer(meta, key)
    if isinstance(answer, str):
        answer, _ = parse_answer(Question(key, "confirm", ""), answer)
    return answer is True


def _selection_for(meta: Meta, record: AnimeZRecord, title: str, coverage: str) -> AnimeZSelection:
    complete = record.format_name == "MOVIE"
    if record.airing == "finished" and record.episode_count:
        whole_pack = re.fullmatch(r"E?0*1-E?0*([1-9]\d*)", coverage, re.I)
        complete |= bool(meta.tv_pack and whole_pack and int(whole_pack[1]) == record.episode_count)
        complete |= record.episode_count == 1 and not meta.tv_pack and (not coverage or bool(re.fullmatch(r"E?0*1", coverage, re.I)))
    return {
        "anime_id": record.id,
        "mal_id": meta.mal_id,
        "title": title,
        "year": record.year,
        "format_name": record.format_name,
        "episodes": coverage or None,
        "airing": record.airing,
        "complete": complete,
        "specials": _flag(meta, "animez.specials"),
        "extras": _flag(meta, "animez.extras"),
    }


async def _select_wire(meta: Meta, key: str, label: str, suggested: str, options: dict[str, str]) -> str:
    if suggested:
        if not options:
            return suggested
        candidates = [value for value, title in options.items() if _normalized(suggested) in {_normalized(value), _normalized(title)}]
        if len(candidates) == 1:
            return candidates[0]
    answer = await ask(
        meta,
        Question(
            key,
            "choice" if options else "text",
            f"Choose the AnimeZ {label}" if options else f"Enter the AnimeZ form value for {label}",
            choices=choices_from(options),
            tracker="ANIMEZ",
        ),
    )
    if not isinstance(answer, str) or not answer.strip():
        raise AnimeZUploadError(f"AnimeZ needs a {label} before upload")
    return answer.strip()


async def _language_ids(meta: Meta, form: AnimeZUploadForm, *, subtitle: bool) -> tuple[int, ...]:
    name = "subtitles" if subtitle else "languages"
    label = "subtitle languages" if subtitle else "audio languages"
    options = form.options.get(name) or (form.options.get("subtitle_languages") if subtitle else form.options.get("audio_languages")) or {}
    codes = {code: value for value, title in options.items() if _number(value) > 0 and (code := language_code(title))}
    if not codes:
        codes = LANGUAGE_IDS
    source = meta.subtitle_languages if subtitle else meta.audio_languages
    strings = [source] if isinstance(source, str) else source or []
    languages = [word.strip() for item in strings for word in item.split(",") if word.strip()]
    if subtitle and meta.hardcoded_subs and meta.hardcoded_subs_language:
        languages.append(meta.hardcoded_subs_language)
    if subtitle and not languages and source is not None and not meta.hardcoded_subs:
        return ()
    ids = [codes.get(language_code(value) or "") for value in languages]
    if ids and all(ids):
        return tuple(dict.fromkeys(_number(value) for value in ids))
    options = {value: title for value, title in options.items() if _number(value) > 0}
    if not options:
        options = {"2": "Afar", "45": "English", "80": "Japanese"}
    answer = await ask(
        meta,
        Question(
            "animez.subtitles" if subtitle else "animez.languages",
            "list",
            f"Enter the AnimeZ IDs for {label}, comma separated",
            hint="Detected: " + ", ".join(languages) + ". Known IDs: " + ", ".join(f"{title}={value}" for value, title in options.items())[:240],
            tracker="ANIMEZ",
            empty_ok=subtitle,
        ),
    )
    if not isinstance(answer, list):
        raise AnimeZUploadError(f"AnimeZ needs confirmed {label} before upload")
    values = cast(list[str], answer)
    if (not values and not subtitle) or any(_number(value) <= 0 for value in values):
        raise AnimeZUploadError(f"AnimeZ needs valid {label} before upload")
    return tuple(dict.fromkeys(_number(value) for value in values))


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
    banned_groups: tuple[str, ...] = ()

    def __init__(self, config: dict[str, Any]) -> None:
        self.settings: dict[str, Any] = config.get("TRACKERS", {}).get(self.tracker, {})
        self.cookie_validator = CookieValidator(config)

    def _session(self, cookies: CookieJar) -> httpx.AsyncClient:
        return httpx.AsyncClient(cookies=cookies, timeout=60)

    async def _member_cookies(self, meta: Meta) -> CookieJar:
        cookies = await self.cookie_validator.load_session_cookies(meta, self.tracker)
        if not cookies:
            raise AnimeZUploadError("Add a valid AnimeZ cookie export under data/cookies/ANIMEZ.txt")
        return cookies

    def get_additional_checks(self, meta: Meta) -> bool:
        if meta.category not in self.supported_categories or meta.is_disc or meta.resolution not in RESOLUTIONS:
            raise TrackerRuleError("AnimeZ upload support requires a video release with a supported progressive resolution")
        if meta.mal_id <= 0:
            raise TrackerRuleError("AnimeZ needs a matching MyAnimeList ID; select it during prep or use --mal")
        return True

    async def _catalog(self, client: AnimeZ, meta: Meta) -> tuple[list[AnimeZRecord], dict[str, Any]]:
        queries = dict.fromkeys(title.strip() for title in (meta.title, meta.original_title) if title and title.strip())
        for query in queries:
            payload = await client.search(query)
            entries = {record.id: record for item in cast(list[Any], payload["animes"]) if isinstance(item, dict) and (record := _record(cast(dict[str, Any], item), meta))}
            if entries:
                return list(entries.values()), payload
        raise AnimeZUploadError(f"No supported AnimeZ catalog entry matched MAL {meta.mal_id}")

    async def search_existing(self, meta: Meta) -> list[DupeEntry]:
        if meta.debug:
            return []
        async with self._session(await self._member_cookies(meta)) as session:
            client = AnimeZ(session)
            records, payload = await self._catalog(client, meta)
            if len(records) == 1 and _normalized(records[0].title) != _normalized(meta.title):
                preferred = await client.search(records[0].title)
                if isinstance(preferred.get("torrents"), list):
                    payload = preferred
        rows = payload.get("torrents")
        if not isinstance(rows, list):
            raise AnimeZUploadError("AnimeZ search did not return a torrent list")
        matches = {record.id for record in records}
        results: list[DupeEntry] = []
        for item in cast(list[Any], rows):
            if not isinstance(item, dict):
                raise AnimeZUploadError("AnimeZ search returned an invalid torrent entry")
            row = cast(dict[str, Any], item)
            anime = row.get("anime")
            anime_id = _number(row.get("anime_id") or (cast(dict[str, Any], anime).get("id") if isinstance(anime, dict) else None))
            name = row.get("name") or row.get("title")
            if anime_id and anime_id not in matches:
                continue
            if not isinstance(name, str) or not name.strip():
                raise AnimeZUploadError("AnimeZ search returned a torrent without a name")
            torrent_id = _number(row.get("id"))
            results.append(
                {
                    "name": name,
                    "id": torrent_id or None,
                    "size": _number(row.get("file_size") or row.get("size")),
                    "link": f"{self.torrent_url}{torrent_id}" if torrent_id else None,
                }
            )
        return results

    async def get_name(self, meta: Meta) -> str | None:
        if meta.debug or meta.mal_id <= 0:
            return None
        try:
            async with self._session(await self._member_cookies(meta)) as session:
                records, _ = await self._catalog(AnimeZ(session), meta)
            if len(records) == 1:
                record = records[0]
            else:
                known_id = _number(_answer(meta, "animez.entry"))
                matched = next((item for item in records if item.id == known_id), None)
                if matched is None:
                    return None
                record = matched
            title = _main_title(meta, record)
            if not title:
                return None
            coverage = "" if record.format_name == "MOVIE" else _episode_coverage(meta)
            selection = _selection_for(meta, record, title, coverage)
            report = Path(meta.base_dir) / "tmp" / meta.uuid / "MEDIAINFO_CLEANPATH.txt"
            return review_title(
                meta,
                report,
                title=title,
                year=record.year,
                format_name=record.format_name,
                episodes=selection.get("episodes"),
                airing=record.airing,
                complete=selection.get("complete", False),
                specials=selection.get("specials", False),
                extras=selection.get("extras", False),
            ).name
        except AnimeZUploadError, OSError, ValueError:
            return None

    async def get_payload_preview(self, meta: Meta) -> payload_preview.TrackerPreview:
        name = await self.get_name(meta)
        deferred = {"anime_id": "Matched to the AnimeZ catalog by MyAnimeList ID before upload."}
        if name is None:
            deferred["name"] = "The AnimeZ title is prepared after the AniDB main title and episode coverage are resolved."
        return payload_preview.describe(
            self.tracker,
            {"resolution": meta.resolution, "rip_type": _rip_type(meta), "audio": meta.audio_languages, "subtitles": meta.subtitle_languages},
            name=name,
            deferred=deferred,
        )

    async def validate_credentials(self, meta: Meta) -> bool:
        if meta.debug:
            return True
        try:
            async with self._session(await self._member_cookies(meta)) as session:
                await AnimeZ(session).upload_form()
        except AnimeZUploadError as error:
            logger.info(f"ANIMEZ: {error}", extra={"markup": False})
            meta.tracker_status.setdefault(self.tracker, {})["status_message"] = str(error)
            return False
        return True

    async def _selection(self, client: AnimeZ, meta: Meta) -> AnimeZSelection:
        records, _ = await self._catalog(client, meta)
        if len(records) == 1:
            record = records[0]
        else:
            choices = {str(item.id): f"{item.title} ({item.year}, {item.format_name}) #{item.id}" for item in records}
            answer = await ask(
                meta, Question("animez.entry", "choice", "Which AnimeZ catalog entry matches this release?", choices=choices_from(choices), tracker=self.tracker)
            )
            chosen = next((item for item in records if str(item.id) == answer), None)
            if chosen is None:
                raise AnimeZUploadError("Select the matching AnimeZ catalog entry before uploading")
            record = chosen
        title = _main_title(meta, record)
        if not title:
            value = await ask(
                meta,
                Question("animez.title", "text", "Confirm the exact AniDB main title for AnimeZ", default=record.title, tracker=self.tracker),
            )
            if not isinstance(value, str) or not value.strip():
                raise AnimeZUploadError("AnimeZ requires the AniDB main title before uploading")
            title = value.strip()
        coverage = "" if record.format_name == "MOVIE" else _episode_coverage(meta)
        selection = _selection_for(meta, record, title, coverage)
        if not coverage and not selection.get("complete"):
            kind = "episode range, e.g. 01-12" if meta.tv_pack else "episode number"
            value = await ask(meta, Question("animez.episodes", "text", f"Enter the AnimeZ {kind}", tracker=self.tracker))
            if not isinstance(value, str) or not value.strip():
                raise AnimeZUploadError("AnimeZ needs the release's episode coverage")
            selection = _selection_for(meta, record, title, value.strip())
        return selection

    async def _fields(self, meta: Meta, selection: AnimeZSelection, form: AnimeZUploadForm) -> AnimeZFormValues:
        collection = "complete" if selection.get("complete") or selection["format_name"] == "MOVIE" else "batch" if meta.tv_pack else "single"
        resolution = await _select_wire(meta, "animez.resolution", "resolution", meta.resolution, form.options.get("resolution", {}))
        rip = await _select_wire(meta, "animez.rip_type", "rip type", _rip_type(meta), form.options.get("rip_type", {}))
        collection_value = await _select_wire(meta, "animez.collection", "collection type", collection, form.options.get("collection_type", {}))
        format_value = await _select_wire(meta, "animez.format", "format", selection["format_name"], form.options.get("format", {}))
        notes = meta.description_override or meta.description_inline
        group = (meta.tag or "").removeprefix("-").strip()
        description = "\n\n".join(text for text in (notes, f"Release group: {group}" if group else "") if text)
        coverage = re.fullmatch(r"E?(\d+)(?:-E?(\d+))?", selection.get("episodes") or "", re.I)
        return AnimeZFormValues(
            resolution=resolution,
            rip_type=rip,
            collection_type=collection_value,
            languages=await _language_ids(meta, form, subtitle=False),
            subtitles=await _language_ids(meta, form, subtitle=True),
            description=description,
            anonymous=bool(meta.anon or self.settings.get("anon", False)),
            episode_start=int(coverage[1]) if coverage else None,
            episode_end=int(coverage[2]) if coverage and coverage[2] else None,
            format_value=format_value,
            languages_key="audio_languages[]" if "audio_languages" in form.options and "languages" not in form.options else "languages[]",
            subtitles_key="subtitle_languages[]" if "subtitle_languages" in form.options and "subtitles" not in form.options else "subtitles[]",
        )

    async def upload(self, meta: Meta) -> bool:
        status = meta.tracker_status.setdefault(self.tracker, {})
        try:
            self.get_additional_checks(meta)
            if meta.debug:
                status.update(
                    status_message="Debug mode. AnimeZ will resolve the catalog entry and member form on a real upload.",
                    skip_client_injection=True,
                )
                return True
            announce = self.settings.get("announce_url")
            if not isinstance(announce, str) or not announce:
                raise AnimeZUploadError("Set the personal AnimeZ announce URL in the tracker configuration")
            job = Path(meta.base_dir) / "tmp" / meta.uuid
            async with self._session(await self._member_cookies(meta)) as session:
                client = AnimeZ(session)
                selection = await self._selection(client, meta)
                form = await client.upload_form()
                fields = await self._fields(meta, selection, form)
                result = await client.upload(
                    job, selection, fields, announce=announce, meta=meta, form=form, resolve_fields=lambda editor: self._fields(meta, selection, editor)
                )
        except AnimeZUploadError as error:
            if error.torrent_id is not None:
                status["torrent_id"] = error.torrent_id
            status["status_message"] = str(error)
            return False
        except TrackerRuleError as error:
            status["status_message"] = error.reason
            return False
        except ValueError as error:
            status["status_message"] = str(error)
            return False
        except OSError, TypeError:
            status["status_message"] = "Check the AnimeZ release details and the job's torrent, screenshots, and MediaInfo"
            return False

        status.update(torrent_id=result.torrent_id, status_message=f"AnimeZ published and verified {self.torrent_url}{result.torrent_id}")
        return True
