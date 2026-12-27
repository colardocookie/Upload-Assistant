"""Parse coverage in AnimeZ catalog labels and torrent path components."""

import re
from collections.abc import Iterator

_DASH = r"[-\u2010-\u2015\u2212~\uff5e\u301c]"
_RANGE_SEPARATOR = rf"(?:{_DASH}|to(?=\s|E|\d|$))"
_YEAR = r"(?:19|20)\d{2}(?!\d)"
_CHANNELS = r"(?:2\.0|[57]\.1)"
_AUDIO = r"(?:AAC|FLAC|DD[P+]?|(?:E-?)?AC-?3|Opus|DTS(?:-HD(?:\s+MA)?)?|TrueHD|MP3)"
_TECHNICAL = re.compile(
    rf"\(\s*(?:\d{{4}}|{_YEAR}\s*{_RANGE_SEPARATOR}\s*{_YEAR})\s*\)|\[[a-f0-9]{{8}}\]"
    r"|(?<![a-z0-9])(?:"
    r"\d{3,4}p|\d{3,4}x\d{3,4}|4K|(?:8|10|12)-?bit|Hi10P|Hi444PP"
    r"|[xh]\.?26[45]|AVC|HEVC|AV1|VC-?1|MPEG-?2|VP9"
    rf"|{_AUDIO}(?:\s*{_CHANNELS})?|{_CHANNELS}"
    r"|HDR(?:10\+?)?|DV|DoVi|HLG"
    r"|WEB(?:-?DL|Rip)|Blu-?Ray|BD(?:Rip|MV)?|DVD(?:Rip)?|HDTV|REMUX"
    r")(?![a-z0-9])(?P<group>-[a-z][a-z0-9._-]*(?=\s*$))?",
    re.I,
)
_EPISODE_WORD = r"(?:Episodes?|Eps?|E)(?![a-z])"
_EPISODE_PREFIX = rf"{_EPISODE_WORD}[.\s#:]*"
_TEXT_TAG = re.compile(r"\[([a-z0-9 ._'-]*)\]", re.I)
_TAG_NUMBER = re.compile(rf"(?<![a-z0-9])(?:{_EPISODE_PREFIX}|[Sxv])?\d", re.I)
_EMPTY_WRAPPER = re.compile(r"\(\s*\)|\[\s*\]")


def _without_metadata(label: str) -> str:
    # Remove technical numbers first. Group and language tags can then be
    # skipped without swallowing [04], [Ep04] or [Group-E04]. A group
    # name can itself contain embedded digits, as in [Subs4U].
    # A terminal -Group attached to a codec is metadata, but -E04 is not.
    label = _TECHNICAL.sub(lambda tag: tag["group"] if tag["group"] and _TAG_NUMBER.search(tag["group"]) else " ", label)
    label = _TEXT_TAG.sub(lambda tag: tag[0] if _TAG_NUMBER.search(tag[1]) else " ", label)
    # A removed inner wrapper can leave another empty pair, e.g. [(BD)].
    while True:
        label, removed = _EMPTY_WRAPPER.subn(" ", label)
        if not removed:
            return label


_EPISODE_NUMBER = r"\d{1,6}"
_EXPLICIT_START = r"(?:S\d+|(?<![a-z0-9]))"
# Without a label or title delimiter, accept a compact range or an isolated
# number. A leading number in a title like "86 - 02-03" is not an episode.
_BARE_START = rf"(?:^(?=\d+(?:v\d+)?$)|(?<![a-z0-9])(?={_EPISODE_NUMBER}(?:v\d+)?{_RANGE_SEPARATOR}\s*(?:{_EPISODE_PREFIX})?\d))"
_SEASON_PREFIX = r"(?:S|Season(?:[ ._]*|-))"
_SEASON_NUMBER = r"\d{1,3}(?:v\d+)?"
_SEASON_START = rf"(?<![a-z0-9])(?:Seasons?|S)(?:[ ._:#]*|-)[(\[]?{_SEASON_NUMBER}"
# A spaced dash can introduce a real episode range ("S01 - 02 to 04").
# Leave it for the episode parser unless followed by a separate range.
_SEASON_RANGE = re.compile(
    rf"{_SEASON_START}(?!\s+-\s+)\s*{_RANGE_SEPARATOR}\s*(?:{_SEASON_PREFIX})?{_SEASON_NUMBER}(?=[\W_]|$)"
    rf"|{_SEASON_START}\s+-\s+{_SEASON_NUMBER}(?=\s+-\s+{_BARE_START})"
    rf"|(?<![a-z0-9]){_SEASON_NUMBER}\s*{_RANGE_SEPARATOR}\s*{_SEASON_NUMBER}\s+Seasons\b",
    re.I,
)
_PRIOR_SEASON = re.compile(rf"{_SEASON_START}\s*$", re.I)
_EPISODE_LABEL = re.compile(
    rf"(?:{_EXPLICIT_START}{_EPISODE_PREFIX}|(?:(?P<delimiter>\s-\s+)|{_BARE_START})(?!{_YEAR}))"
    rf"(?P<first>{_EPISODE_NUMBER})(?:v\d+)?"
    rf"(?:\s*{_RANGE_SEPARATOR}\s*(?:{_EPISODE_PREFIX}|(?!{_YEAR}))(?P<last>{_EPISODE_NUMBER})(?:v\d+)?)?"
    r"(?=$|[\W_]|[a-z]+\d)"
    rf"|{_EXPLICIT_START}{_EPISODE_WORD}(?=\D*\d)",
    re.I,
)
_CONTINUATION = re.compile(rf"\s*(?:{_RANGE_SEPARATOR}|[&/,]|\+(?!\s*(?:Specials|Extras)\b)|through\b|thru\b)", re.I)


def episode_ranges(label: str) -> Iterator[tuple[int, int, bool] | None]:
    """Yield ranges with a continuation flag, or None for unresolved episode text."""
    label = _SEASON_RANGE.sub(" ", _without_metadata(label).strip())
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
    r"(?<![a-z0-9])(?:"
    r"(?P<ordinal>\d{1,3})(?:st|nd|rd|th)[ ._-]*Season"
    rf"|{_SEASON_PREFIX}(?P<number>\d{{1,3}})(?:E\d+)?"
    r"|Seasons?)(?:v\d+)?(?=[\W_]|to\d|$)",
    re.I,
)
_SEASON_CONTINUATION = re.compile(rf"[\s._\]]*(?:{_DASH}|[,&+]|to|and\b)[\s._\[]*(?:{_SEASON_PREFIX})?\d{{1,3}}(?:v\d+)?(?=[\W_]|$)", re.I)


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
