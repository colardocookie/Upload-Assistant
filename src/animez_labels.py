"""Parse coverage in AnimeZ catalog labels and torrent path components."""

import re
from collections.abc import Iterator

_DASH = r"[-\u2010-\u2015\u2212~\uff5e\u301c]"
_SPACED_DASH = rf"\s+{_DASH}\s+"
_RANGE_SEPARATOR = rf"(?:{_DASH}|to(?=\s|E|\d|$))"
_YEAR = r"(?:19|20)\d{2}(?!\d)"
_CHANNELS = r"(?:2\.0|[57]\.1)"
_AUDIO = r"(?:AAC|FLAC|DD[P+]?|(?:E-?)?AC-?3|Opus|DTS(?:-HD(?:\s+MA)?)?|TrueHD|MP3)"
_MEDIA_TAG = (
    r"(?<![a-z0-9])(?:"
    r"\d{3,4}p|\d{3,4}\s*[x\u00d7]\s*\d{3,4}|4K|(?:8|10|12)-?bit|Hi10P|Hi444PP"
    r"|[xh]\.?26[45]|AVC|HEVC|AV1|VC-?1|MPEG-?2|VP9"
    rf"|{_AUDIO}(?:\s*{_CHANNELS})?|{_CHANNELS}"
    r"|HDR(?:10\+?)?|DV|DoVi|HLG"
    r"|WEB(?:-?DL|Rip)|Blu-?Ray|BD(?:Rip|MV)?|DVD(?:Rip)?|HDTV|REMUX"
    r")(?![a-z0-9])"
)
_TRAILING_TAGS = rf"(?=(?:\s*(?:\[[^\[\]]*\]|\([^()]*\)|(?>{_MEDIA_TAG})))*\s*$)"
_TECHNICAL = re.compile(
    rf"\(\s*(?:\d{{4}}|{_YEAR}\s*{_RANGE_SEPARATOR}\s*(?:{_YEAR}|\d{{2}}))\s*\)|\[[a-f0-9]{{8}}\]"
    rf"|{_MEDIA_TAG}(?P<group>-[a-z][a-z0-9._-]*{_TRAILING_TAGS})?",
    re.I,
)
_EPISODE_NAME = r"(?:Episodes?|Eps?)"
_EPISODE_WORD = rf"(?:{_EPISODE_NAME}|E)(?![a-z])"
_EPISODE_PREFIX = rf"{_EPISODE_WORD}[.\s#:]*"
# Without digits, require an explicit field or a recognizable coverage
# value. A title like "The Episode of Dawn" is not a coverage claim.
_EPISODE_FIELD = rf"(?<!\w){_EPISODE_NAME}\b\.?(?=\s*[:#=]|\s+{_DASH}(?:\s|$)|\s+(?:all|complete|specials?|unknown|tba|tbd|tbc|pending)\b)"
_TEXT_TAG = re.compile(r"\[([a-z0-9 ._'-]*)\]", re.I)
_TAG_COVERAGE = re.compile(rf"(?<![a-z0-9])(?:{_EPISODE_PREFIX}|[Sxv])?\d|{_EPISODE_FIELD}", re.I)
_EMPTY_WRAPPER = re.compile(r"\([\s.,\-/+&|:;]*\)|\[[\s.,\-/+&|:;]*\]")


def _without_metadata(label: str) -> str:
    # Remove technical numbers first. Group and language tags can then be
    # skipped without swallowing [04], [Ep04] or [Group-E04]. A group
    # name can itself contain embedded digits, as in [Subs4U].
    # A codec's -Group may precede more tags. Leave those tags for
    # independent inspection so [Ep04] still counts after -Group.
    label = _TECHNICAL.sub(lambda tag: tag["group"] if tag["group"] and _TAG_COVERAGE.search(tag["group"]) else " ", label)
    label = _TEXT_TAG.sub(lambda tag: tag[0] if _TAG_COVERAGE.search(tag[1]) else " ", label)
    # A removed inner wrapper can leave another empty pair, e.g. [(BD)].
    while True:
        label, removed = _EMPTY_WRAPPER.subn(" ", label)
        if not removed:
            return label


_EPISODE_NUMBER = r"\d{1,6}"
_EXPLICIT_START = r"(?:S\d+|(?<![a-z0-9]))"
_ISOLATED_EPISODE = re.compile(rf"(?!{_YEAR})({_EPISODE_NUMBER})(?:v\d+)?", re.I)
_BARE_START = rf"(?<![a-z0-9])(?={_EPISODE_NUMBER}(?:v\d+)?{_RANGE_SEPARATOR}\s*(?:{_EPISODE_PREFIX})?\d)"
_SEASON_PREFIX = r"(?:S|Season(?:[ ._]*|-))"
_SEASON_NUMBER = r"\d{1,3}(?:v\d+)?"
_ORDINAL_SEASON = r"(?P<ordinal>\d{1,3})(?:st|nd|rd|th)[ ._-]*Season"
_SEASON_HEADING = re.compile(
    rf"(?<![a-z0-9])(?:{_ORDINAL_SEASON}(?={_SPACED_DASH})"
    rf"|{_SEASON_NUMBER}\s*{_RANGE_SEPARATOR}\s*{_SEASON_NUMBER}\s+Seasons\b"
    rf"|(?P<heading>Seasons?){_SPACED_DASH}(?=[(\[]?\d))",
    re.I,
)
_SEASON_START = rf"(?<![a-z0-9])(?:Seasons?|S)(?:[ ._:#]*|{_DASH})[(\[]?{_SEASON_NUMBER}"
# A spaced dash can introduce a real episode range ("S01 - 02 to 04").
# Leave it for the episode parser unless followed by a separate range.
_SEASON_RANGE = re.compile(
    rf"{_SEASON_START}(?!{_SPACED_DASH})\s*{_RANGE_SEPARATOR}\s*(?:{_SEASON_PREFIX})?{_SEASON_NUMBER}(?=[\W_]|$)"
    rf"|{_SEASON_START}{_SPACED_DASH}{_SEASON_NUMBER}(?={_SPACED_DASH}{_BARE_START})",
    re.I,
)
_PRIOR_SEASON = re.compile(rf"{_SEASON_START}\s*$", re.I)
_EPISODE_LABEL = re.compile(
    rf"(?:{_EXPLICIT_START}{_EPISODE_PREFIX}|(?:(?P<delimiter>{_SPACED_DASH})|{_BARE_START})(?!{_YEAR}))"
    rf"(?P<first>{_EPISODE_NUMBER})(?:v\d+)?"
    rf"(?:\s*{_RANGE_SEPARATOR}\s*(?:{_EPISODE_PREFIX}|(?!{_YEAR}))(?P<last>{_EPISODE_NUMBER})(?:v\d+)?)?"
    r"(?=$|[\W_]|[a-z]+\d)"
    rf"|{_EXPLICIT_START}{_EPISODE_WORD}(?=\D*\d)|{_EPISODE_FIELD}",
    re.I,
)
_CONTINUATION = re.compile(rf"\s*(?:{_RANGE_SEPARATOR}|[&/,]|\+(?!\s*(?:Specials|Extras)\b)|through\b|thru\b)", re.I)


def episode_ranges(label: str) -> Iterator[tuple[int, int, bool] | None]:
    """Yield ranges with a continuation flag, or None for unresolved episode text."""
    # Stripping a year or group can leave just a numeric title such as "86".
    if isolated := _ISOLATED_EPISODE.fullmatch(label.strip()):
        number = int(isolated[1])
        yield number, number, False
        return
    # Normalize "Seasons - 1-2" to "Seasons 1-2". Remove headings like
    # "2nd Season" and "1-2 Seasons" but keep their following episode dash.
    label = _without_metadata(label).strip()
    label = _SEASON_HEADING.sub(r"\g<heading> ", label)
    label = _SEASON_RANGE.sub(" ", label)
    for episode in _EPISODE_LABEL.finditer(label):
        first, last = episode["first"], episode["last"]
        # Neither a malformed explicit expression nor an ambiguous single
        # number in "S01 - 02" provides reliable bounds.
        if first is None or (not last and episode["delimiter"] and _PRIOR_SEASON.search(label[: episode.start()])):
            yield None
            continue
        tail = label[episode.end() :]
        yield int(first), int(last or first), bool(_CONTINUATION.match(tail) or re.search(r"\d", tail))


_SEASON_LABEL = re.compile(
    rf"(?<![a-z0-9])(?:{_ORDINAL_SEASON}"
    rf"|{_SEASON_PREFIX}(?P<number>\d{{1,3}})(?:E\d+)?"
    r"|Seasons?)(?:v\d+)?(?=[\W_]|to\d|$)",
    re.I,
)
_SEASON_CONTINUATION = re.compile(rf"[\s._\])]*(?:{_DASH}|[,&+]|to|and\b)[\s._\[(]*(?:{_SEASON_PREFIX})?\d{{1,3}}(?:v\d+)?(?=[\W_]|$)", re.I)


def season_labels(component: str, *, filename: bool) -> Iterator[int | None]:
    """Yield explicit seasons and flag ambiguous or multi-season labels with None."""
    for label in _SEASON_LABEL.finditer(component):
        value = label["ordinal"] or label["number"]
        yield int(value) if value else None
        suffix = _without_metadata(component[label.end() :])
        # In a filename, the spaced dash in "2nd Season - 01" introduces
        # an episode. In a directory it can introduce another season.
        if filename and re.match(r"\s+-\s+\d", suffix):
            continue
        if _SEASON_CONTINUATION.match(suffix):
            yield None
