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
from src.anidb_titles import resolve_anidb_main_title
from src.console import PromptBlockedError, check_prompt_allowed, logger
from src.cookie_auth import CookieValidator
from src.dupe_checking import DupeEntry
from src.exceptions import TrackerRuleError
from src.manual_input import Question, ask, choices_from, is_interactive, parse_answer
from src.meta import Meta
from src.slot_rules.profile import language_code
from src.trackers.animez import FORMATS, MAX_TORRENT, RESOLUTIONS, VIDEO_EXTENSIONS, _media_tags, _screens, make_candidate, prepare, review_title, verify_candidate

ORIGIN = "https://animez.to"
PROVISIONAL_PREFIX = "[Provisional] "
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
    anidb_id: int = 0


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
        always_resolve_fields: bool = False,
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
            if editor.options != form.options or always_resolve_fields:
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
    mal_id = _number(
        external.get("mal")
        or external.get("mal_id")
        or external.get("myanimelist")
        or item.get("mal_id")
        or item.get("myanimelist_id")
    )
    anime_id = _number(item.get("id"))
    main_title = str(item.get("title_anidb") or item.get("anidb_title") or item.get("anidb_main_title") or "").strip()
    title = str(item.get("title_romaji") or item.get("title") or main_title).strip()
    year = _number(item.get("year") or item.get("release_year") or item.get("season_year")) or _number(meta.year)
    raw_format = str(item.get("format") or "").strip().upper().replace("-", "_").replace(" ", "_")
    format_name = {"TV_SERIES": "TV", "TV_SHOW": "TV", "FILM": "MOVIE"}.get(raw_format, raw_format)
    if mal_id != meta.mal_id or anime_id <= 0 or not title or not 1000 <= year <= 9999 or format_name not in FORMATS:
        return None
    status = str(item.get("status") or "").strip().casefold()
    airing = {"airing": "ongoing", "releasing": "ongoing", "ongoing": "ongoing", "finished": "finished", "completed": "finished"}.get(status)
    episode_count = _number(item.get("episode_count") or item.get("episodes"))
    anidb_id = _number(external.get("anidb") or external.get("anidb_id") or item.get("anidb_id"))
    return AnimeZRecord(anime_id, title, year, format_name, airing, main_title, episode_count, anidb_id)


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
            match = re.search(r"\s-\s(\d+)(?:v\d+)?(?=\s|[\[\(._]|$)", path.stem, re.I)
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


def _resolved_coverage(meta: Meta, format_name: str) -> str:
    if format_name == "MOVIE":
        return ""
    answered = _answer(meta, "animez.episodes")
    if isinstance(answered, str) and answered.strip():
        return answered.strip()
    return _episode_coverage(meta)


def _main_title(meta: Meta, record: AnimeZRecord) -> str:
    title = _answer(meta, "animez.title")
    return title.strip() if isinstance(title, str) and title.strip() else record.main_title


def _flag(meta: Meta, key: str) -> bool:
    answer = _answer(meta, key)
    if isinstance(answer, str):
        answer, _ = parse_answer(Question(key, "confirm", ""), answer)
    return answer is True


def _report_path(meta: Meta) -> Path | None:
    if not meta.base_dir or not meta.uuid:
        return None
    return Path(meta.base_dir) / "tmp" / meta.uuid / "MEDIAINFO_CLEANPATH.txt"


@dataclass(frozen=True)
class _PreviewResolution:
    name: str
    confirmed: bool
    note: str = ""
    record: AnimeZRecord | None = None
    collection: str = ""
    needs_prompt: bool = False


def _best_effort_title(
    meta: Meta,
    *,
    title: str,
    year: int,
    format_name: str,
    coverage: str = "",
    complete: bool = False,
    specials: bool = False,
    extras: bool = False,
) -> str:
    base = title.strip()
    if not base:
        return ""
    group = (meta.tag or "").removeprefix("-").strip().strip("[]")
    name = base.removesuffix(f" [{group}]") if group else base
    has_year = bool(re.search(r"\([12]\d{3}\)", name))
    is_complete = complete or format_name == "MOVIE"
    if meta.tv_pack and not is_complete and meta.season and not has_year and not re.search(r"\bSeason\s+\d+\b", name, re.I):
        season_match = re.fullmatch(r"S?(\d+)", str(meta.season).strip(), re.I)
        if season_match and int(season_match[1]) != 1:
            name += f" (Season {int(season_match[1]):02d})"
    if not is_complete and coverage:
        match = re.fullmatch(r"E?(\d+)(?:-E?(\d+))?", coverage, re.I)
        if match:
            formatted = f"{int(match[1]):02d}-{int(match[2]):02d}" if match[2] else f"{int(match[1]):02d}"
            name += f" - {formatted}"
        else:
            name += f" - {coverage}"
    if specials and meta.tv_pack:
        name += " + Specials"
    if extras and meta.type == "REMUX" and format_name != "MOVIE":
        name += " + Extras"
    if not has_year and 1000 <= year <= 9999:
        name += f" ({year})"
    tags: list[str] = []
    with suppress(OSError, ValueError):
        tags = _media_tags(meta, _report_path(meta), [], require_report=False)
    if group:
        name += f" [{group}]"
    name += "".join(f" [{tag}]" for tag in tags)
    return name


def _format_preview_title(
    meta: Meta,
    *,
    title: str,
    year: int,
    format_name: str,
    episodes: str | None = None,
    airing: str | None = None,
    complete: bool = False,
    specials: bool = False,
    extras: bool = False,
) -> tuple[str, str, str]:
    has_year = bool(re.search(r"\([12]\d{3}\)", title))
    if not has_year and not 1000 <= year <= 9999:
        fallback = _best_effort_title(
            meta,
            title=title,
            year=year,
            format_name=format_name,
            coverage=episodes or "",
            complete=complete,
            specials=specials,
            extras=extras,
        )
        return fallback, "", "Release year is missing"
    try:
        reviewed = review_title(
            meta,
            _report_path(meta),
            title=title,
            year=year,
            format_name=format_name,
            episodes=episodes,
            airing=airing,
            complete=complete,
            specials=specials,
            extras=extras,
            require_report=False,
        )
        return reviewed.name, reviewed.collection, ""
    except (OSError, ValueError) as error:
        fallback = _best_effort_title(
            meta,
            title=title,
            year=year,
            format_name=format_name,
            coverage=episodes or "",
            complete=complete,
            specials=specials,
            extras=extras,
        )
        return fallback, "", str(error)


def _local_title(meta: Meta) -> str:
    answered = _answer(meta, "animez.title")
    base = answered.strip() if isinstance(answered, str) and answered.strip() else (meta.title or meta.original_title or meta.name or "").strip()
    if not base:
        return ""
    year = _number(meta.year)
    format_name = "MOVIE" if meta.category == "MOVIE" else "TV"
    coverage = _resolved_coverage(meta, format_name)
    specials = _flag(meta, "animez.specials")
    extras = _flag(meta, "animez.extras")
    formatted, _, _ = _format_preview_title(
        meta,
        title=base,
        year=year,
        format_name=format_name,
        episodes=coverage or None,
        complete=format_name == "MOVIE",
        specials=specials,
        extras=extras,
    )
    return formatted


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


async def _language_ids(
    meta: Meta,
    form: AnimeZUploadForm,
    *,
    subtitle: bool,
    defer_if_missing_options: bool = False,
) -> tuple[tuple[int, ...], bool]:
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
        return (), False
    ids = [codes.get(language_code(value) or "") for value in languages]
    if ids and all(ids):
        return tuple(dict.fromkeys(_number(value) for value in ids)), False
    if subtitle and defer_if_missing_options and not options:
        return (), True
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
    return tuple(dict.fromkeys(_number(value) for value in values)), False


def _video_source(meta: Meta) -> Path | None:
    candidates: list[Any] = [meta.video, meta.path, *(meta.filelist or [])]
    for item in candidates:
        if not item:
            continue
        path = Path(str(item))
        if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS:
            return path
    return None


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
        self.config = config
        self.settings: dict[str, Any] = config.get("TRACKERS", {}).get(self.tracker, {})
        self.cookie_validator = CookieValidator(config)
        self._preview_prompted = False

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
        answered = _answer(meta, "animez.title")
        candidates = (meta.title, meta.original_title, answered if isinstance(answered, str) else "")
        queries = dict.fromkeys(title.strip() for title in candidates if title and title.strip())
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

    async def _lookup_anidb_main_title(self, meta: Meta, record: AnimeZRecord) -> str:
        return await resolve_anidb_main_title(
            mal_id=meta.mal_id,
            anidb_id=record.anidb_id,
            base_dir=meta.base_dir or "",
            config=self.config,
        )

    async def _ask_entry(self, meta: Meta, records: list[AnimeZRecord]) -> AnimeZRecord | None:
        choices = {str(item.id): f"{item.title} ({item.year}, {item.format_name}) #{item.id}" for item in records}
        answer = await ask(
            meta,
            Question(
                "animez.entry",
                "choice",
                "Which AnimeZ catalog entry matches this release?",
                title="AnimeZ catalog entry",
                choices=choices_from(choices),
                tracker=self.tracker,
            ),
        )
        return next((item for item in records if str(item.id) == answer), None)

    async def _ask_title(self, meta: Meta, record: AnimeZRecord, provisional_title: str = "") -> str:
        summary: dict[str, str] = {"Catalog": f"{record.title} ({record.year}, {record.format_name})"}
        if provisional_title:
            summary["Provisional title"] = provisional_title
        value = await ask(
            meta,
            Question(
                "animez.title",
                "text",
                "Confirm the exact AniDB main title for AnimeZ",
                title="AnimeZ AniDB main title",
                default=record.title,
                hint="Keep any parenthesized year that belongs to the AniDB main title.",
                summary=summary,
                tracker=self.tracker,
            ),
        )
        return value.strip() if isinstance(value, str) and value.strip() else ""

    async def _ask_episodes(self, meta: Meta, record: AnimeZRecord) -> str:
        kind = "episode range, e.g. 01-12" if meta.tv_pack else "episode number"
        value = await ask(
            meta,
            Question(
                "animez.episodes",
                "text",
                f"Enter the AnimeZ {kind}",
                title="AnimeZ episode coverage",
                summary={"Catalog": f"{record.title} ({record.year}, {record.format_name})"},
                tracker=self.tracker,
            ),
        )
        return value.strip() if isinstance(value, str) and value.strip() else ""

    def _provisional_for_record(self, meta: Meta, record: AnimeZRecord, title: str, coverage: str) -> tuple[str, str]:
        selection = _selection_for(meta, record, title, coverage)
        formatted, _, error = _format_preview_title(
            meta,
            title=title,
            year=record.year,
            format_name=record.format_name,
            episodes=selection.get("episodes"),
            airing=record.airing,
            complete=selection.get("complete", False),
            specials=selection.get("specials", False),
            extras=selection.get("extras", False),
        )
        return formatted, error

    async def _resolve_preview(self, meta: Meta, *, allow_prompt: bool) -> _PreviewResolution:
        if meta.debug:
            return _PreviewResolution(
                name=_local_title(meta),
                confirmed=False,
                note="Debug mode skips AnimeZ catalog lookup; the exact AniDB title is resolved on a real upload.",
            )
        if meta.mal_id <= 0:
            return _PreviewResolution(
                name=_local_title(meta),
                confirmed=False,
                note="Set the MyAnimeList ID (--mal) to match the AnimeZ catalog and confirm the AniDB main title.",
            )
        try:
            async with self._session(await self._member_cookies(meta)) as session:
                records, _ = await self._catalog(AnimeZ(session), meta)
        except AnimeZUploadError as error:
            logger.debug(f"ANIMEZ: preview catalog lookup fell back to provisional title: {error}", extra={"markup": False})
            return _PreviewResolution(
                name=_local_title(meta),
                confirmed=False,
                note=f"{error}. Confirm the AnimeZ catalog match and AniDB main title before upload.",
            )

        if len(records) == 1:
            record = records[0]
        else:
            known_id = _number(_answer(meta, "animez.entry"))
            matched = next((item for item in records if item.id == known_id), None)
            if matched is None:
                if allow_prompt and is_interactive(meta):
                    check_prompt_allowed()
                    self._preview_prompted = True
                    matched = await self._ask_entry(meta, records)
                if matched is None:
                    sample = records[0]
                    provisional, _ = self._provisional_for_record(meta, sample, _main_title(meta, sample) or sample.title, _resolved_coverage(meta, sample.format_name))
                    return _PreviewResolution(
                        name=provisional,
                        confirmed=False,
                        note="Multiple AnimeZ catalog entries matched; select the entry before upload.",
                        record=sample,
                        needs_prompt=is_interactive(meta) and not allow_prompt,
                    )
            record = matched

        coverage = _resolved_coverage(meta, record.format_name)
        title = _main_title(meta, record)
        if not title:
            title = await self._lookup_anidb_main_title(meta, record)
        if not title:
            provisional, _ = self._provisional_for_record(meta, record, record.title, coverage)
            if allow_prompt and is_interactive(meta):
                check_prompt_allowed()
                self._preview_prompted = True
                title = await self._ask_title(meta, record, provisional)
            if not title:
                return _PreviewResolution(
                    name=provisional,
                    confirmed=False,
                    note="Provisional title uses the catalog name. Confirm the exact AniDB main title before upload (or pass --answer animez.title=...).",
                    record=record,
                    needs_prompt=is_interactive(meta) and not allow_prompt,
                )

        selection = _selection_for(meta, record, title, coverage)
        if record.format_name != "MOVIE" and not coverage and not selection.get("complete"):
            if allow_prompt and is_interactive(meta):
                check_prompt_allowed()
                self._preview_prompted = True
                answered = await self._ask_episodes(meta, record)
                if answered:
                    coverage = answered
                    selection = _selection_for(meta, record, title, coverage)
            if not coverage and not selection.get("complete"):
                provisional, _ = self._provisional_for_record(meta, record, title, coverage)
                return _PreviewResolution(
                    name=provisional,
                    confirmed=False,
                    note="Episode coverage could not be inferred automatically; confirm it before upload (or pass --answer animez.episodes=...).",
                    record=record,
                    needs_prompt=is_interactive(meta) and not allow_prompt,
                )

        formatted, collection, error = _format_preview_title(
            meta,
            title=title,
            year=record.year,
            format_name=record.format_name,
            episodes=selection.get("episodes"),
            airing=record.airing,
            complete=selection.get("complete", False),
            specials=selection.get("specials", False),
            extras=selection.get("extras", False),
        )
        if error:
            logger.debug(f"ANIMEZ: preview title check fell back to provisional title: {error}", extra={"markup": False})
            return _PreviewResolution(
                name=formatted,
                confirmed=False,
                note=f"{error}.",
                record=record,
            )
        return _PreviewResolution(name=formatted, confirmed=True, record=record, collection=collection)

    async def get_name(self, meta: Meta) -> str | None:
        try:
            resolution = await self._resolve_preview(meta, allow_prompt=is_interactive(meta))
        except PromptBlockedError:
            resolution = await self._resolve_preview(meta, allow_prompt=False)
        if not resolution.name:
            return None
        return resolution.name if resolution.confirmed else f"{PROVISIONAL_PREFIX}{resolution.name}"

    async def get_payload_preview(self, meta: Meta) -> payload_preview.TrackerPreview:
        resolution = await self._resolve_preview(meta, allow_prompt=False)
        if resolution.needs_prompt and not self._preview_prompted:
            check_prompt_allowed()
        data: dict[str, Any] = {}
        deferred: dict[str, str] = {}
        if resolution.confirmed:
            preview_name: str | None = resolution.name
            data["name"] = resolution.name
        else:
            preview_name = f"{PROVISIONAL_PREFIX}{resolution.name}" if resolution.name else None
            if resolution.name:
                data["provisional_name"] = resolution.name
            deferred["name"] = resolution.note or "The AnimeZ title is prepared after the AniDB main title and episode coverage are resolved."
        if resolution.record is not None:
            data["anime_id"] = resolution.record.id
            data["format"] = resolution.record.format_name
        else:
            deferred["anime_id"] = "Matched to the AnimeZ catalog by MyAnimeList ID before upload."
        if resolution.collection:
            data["collection"] = resolution.collection
        data.update(
            {
                "resolution": meta.resolution,
                "rip_type": _rip_type(meta),
                "audio": meta.audio_languages,
                "subtitles": meta.subtitle_languages,
            }
        )
        return payload_preview.describe(
            self.tracker,
            data,
            name=preview_name,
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
            chosen = await self._ask_entry(meta, records)
            if chosen is None:
                raise AnimeZUploadError("Select the matching AnimeZ catalog entry before uploading")
            record = chosen
        coverage = _resolved_coverage(meta, record.format_name)
        title = _main_title(meta, record)
        if not title:
            title = await self._lookup_anidb_main_title(meta, record)
        if not title:
            provisional, _ = self._provisional_for_record(meta, record, record.title, coverage)
            title = await self._ask_title(meta, record, provisional)
            if not title:
                raise AnimeZUploadError("AnimeZ requires the AniDB main title before uploading")
        selection = _selection_for(meta, record, title, coverage)
        if record.format_name != "MOVIE" and not coverage and not selection.get("complete"):
            value = await self._ask_episodes(meta, record)
            if not value:
                raise AnimeZUploadError("AnimeZ needs the release's episode coverage")
            selection = _selection_for(meta, record, title, value)
        return selection

    async def _capture_screenshots(self, video: Path, meta: Meta, count: int) -> None:
        from src.takescreens import TakeScreens

        await TakeScreens(self.config).screenshots(
            str(video),
            video.name,
            meta.uuid,
            meta.base_dir,
            meta,
            num_screens=count,
            force_screenshots=True,
            cleanup_after_capture=False,
            capture_group="main",
        )

    async def _ensure_screenshots(self, job: Path, meta: Meta) -> None:
        try:
            _screens(job, meta)
            return
        except ValueError as error:
            if "six distinct" not in str(error).lower():
                raise
        if meta.is_disc:
            return
        video = _video_source(meta)
        if video is None:
            return
        from src import screenshot_manifest

        existing = len(screenshot_manifest.files(job.parent.parent, job.name, "main"))
        missing = max(1, 6 - existing)
        logger.info(f"ANIMEZ: Capturing {missing} additional full-size screenshot(s) to meet AnimeZ's 6-screenshot minimum.")
        await self._capture_screenshots(video, meta, missing)

    async def _fields(
        self,
        meta: Meta,
        selection: AnimeZSelection,
        form: AnimeZUploadForm,
        *,
        defer_missing_subtitles: bool = False,
    ) -> tuple[AnimeZFormValues, bool]:
        collection = "complete" if selection.get("complete") or selection["format_name"] == "MOVIE" else "batch" if meta.tv_pack else "single"
        resolution = await _select_wire(meta, "animez.resolution", "resolution", meta.resolution, form.options.get("resolution", {}))
        rip = await _select_wire(meta, "animez.rip_type", "rip type", _rip_type(meta), form.options.get("rip_type", {}))
        collection_value = await _select_wire(meta, "animez.collection", "collection type", collection, form.options.get("collection_type", {}))
        format_value = await _select_wire(meta, "animez.format", "format", selection["format_name"], form.options.get("format", {}))
        notes = meta.description_override or meta.description_inline
        group = (meta.tag or "").removeprefix("-").strip()
        description = "\n\n".join(text for text in (notes, f"Release group: {group}" if group else "") if text)
        coverage = re.fullmatch(r"E?(\d+)(?:-E?(\d+))?", selection.get("episodes") or "", re.I)
        languages, _ = await _language_ids(meta, form, subtitle=False)
        subtitles, subtitles_deferred = await _language_ids(meta, form, subtitle=True, defer_if_missing_options=defer_missing_subtitles)
        return (
            AnimeZFormValues(
                resolution=resolution,
                rip_type=rip,
                collection_type=collection_value,
                languages=languages,
                subtitles=subtitles,
                description=description,
                anonymous=bool(meta.anon or self.settings.get("anon", False)),
                episode_start=int(coverage[1]) if coverage else None,
                episode_end=int(coverage[2]) if coverage and coverage[2] else None,
                format_value=format_value,
                languages_key="audio_languages[]" if "audio_languages" in form.options and "languages" not in form.options else "languages[]",
                subtitles_key="subtitle_languages[]" if "subtitle_languages" in form.options and "subtitles" not in form.options else "subtitles[]",
            ),
            subtitles_deferred,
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
                await self._ensure_screenshots(job, meta)
                prepare(job, **selection, meta=meta)
                form = await client.upload_form()
                fields, subtitles_deferred = await self._fields(meta, selection, form, defer_missing_subtitles=True)

                async def resolve_editor_fields(editor: AnimeZUploadForm) -> AnimeZFormValues:
                    resolved, _ = await self._fields(meta, selection, editor, defer_missing_subtitles=False)
                    return resolved

                result = await client.upload(
                    job,
                    selection,
                    fields,
                    announce=announce,
                    meta=meta,
                    form=form,
                    resolve_fields=resolve_editor_fields,
                    always_resolve_fields=subtitles_deferred,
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
