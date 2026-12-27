"""Parse coverage in AnimeZ catalog labels and torrent path components."""

import re
from collections.abc import Iterator

_CHANNELS = r"(?:2\.0|[57]\.1)"
_AUDIO = r"(?:AAC|FLAC|DD[P+]?|(?:E-?)?AC-?3|Opus|DTS(?:-HD(?:\s+MA)?)?|TrueHD|MP3)"
_TECHNICAL = re.compile(
    r"\(\d{4}\)|\[[a-f0-9]{8}\]"
    r"|(?<![a-z0-9])(?:"
    r"\d{3,4}p|4K|(?:8|10|12)-?bit|Hi10P|Hi444PP"
    r"|[xh]\.?26[45]|AVC|HEVC|AV1|VC-?1|MPEG-?2|VP9"
    rf"|{_AUDIO}(?:\s*{_CHANNELS})?|{_CHANNELS}"
    r"|HDR(?:10\+?)?|DV|DoVi|HLG"
    r"|WEB(?:-?DL|Rip)|Blu-?Ray|BD(?:Rip|MV)?|DVD(?:Rip)?|HDTV|REMUX"
    r")(?![a-z0-9])",
    re.I,
)
_EPISODE_PREFIX = r"(?:Episodes?|Eps?|E)[.\s#]*"
_TEXT_TAG = re.compile(r"\[([a-z0-9 ._'-]*)\]", re.I)
_TAG_NUMBER = re.compile(rf"(?<![a-z0-9])(?:{_EPISODE_PREFIX}|[Sxv])?\d", re.I)


def _without_metadata(label: str) -> str:
    # Remove technical numbers first. Group and language tags can then be
    # skipped without swallowing [04], [Ep04] or [Group-E04]. A group
    # name can itself contain embedded digits, as in [Subs4U].
    return _TEXT_TAG.sub(lambda tag: tag[0] if _TAG_NUMBER.search(tag[1]) else " ", _TECHNICAL.sub(" ", label))


_DASH = r"[-\u2010-\u2015\u2212~\uff5e\u301c]"
_RANGE_SEPARATOR = rf"(?:{_DASH}|to(?=\s|E|\d|$))"
_EPISODE_NUMBER = r"(\d{1,6})(?:v\d+)?"
# Without a label or title delimiter, accept a compact range or an isolated
# number. A leading number in a title like "86 - 02-03" is not an episode.
_BARE_START = rf"(?:^(?=\d+(?:v\d+)?$)|(?<![a-z0-9])(?=\d{{1,6}}(?:v\d+)?{_RANGE_SEPARATOR}\s*(?:{_EPISODE_PREFIX})?\d))"
_EPISODE_LABEL = re.compile(
    rf"(?:\s-\s+|(?:S\d+|(?<![a-z0-9])){_EPISODE_PREFIX}|{_BARE_START})"
    rf"{_EPISODE_NUMBER}(?:\s*{_RANGE_SEPARATOR}\s*(?:{_EPISODE_PREFIX})?{_EPISODE_NUMBER})?"
    r"(?=$|[\W_]|[a-z]+\d)",
    re.I,
)
_CONTINUATION = re.compile(rf"\s*(?:{_RANGE_SEPARATOR}|[&/,]|\+(?!\s*(?:Specials|Extras)\b)|through\b|thru\b)", re.I)


def episode_ranges(label: str) -> Iterator[tuple[int, int, bool]]:
    """Yield each range and whether more coverage may follow it."""
    label = _without_metadata(label).strip()
    for episode in _EPISODE_LABEL.finditer(label):
        tail = label[episode.end() :]
        yield int(episode[1]), int(episode[2] or episode[1]), bool(_CONTINUATION.match(tail) or re.search(r"\d", tail))


_SEASON_PREFIX = r"(?:S|Season(?:[ ._]*|-))"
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
