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
    r"\d{3,4}p|\d{3,4}\s*[x\u00d7]\s*\d{3,4}[pi]?|4K|(?:8|10|12)-?bit|Hi10P|Hi444PP"
    r"|[xh]\.?26[45]|AVC|HEVC|AV1|VC-?1|MPEG-?2|VP9"
    rf"|{_AUDIO}(?:\s*{_CHANNELS})?|{_CHANNELS}"
    r"|HDR(?:10\+?)?|DV|DoVi|HLG"
    r"|WEB(?:-?DL|Rip)|Blu-?Ray|BD(?:Rip|MV)?|DVD(?:Rip)?|HDTV|REMUX"
    r")(?![a-z0-9])"
)
_TRAILING_TAGS = rf"(?=(?:\s*(?:\[[^\[\]]*\]|\([^()]*\)|(?>{_MEDIA_TAG})))*\s*$)"
_YEAR_RANGE = rf"{_YEAR}\s*{_RANGE_SEPARATOR}\s*(?:{_YEAR}|\d{{2}})"
_TECHNICAL = re.compile(
    rf"\(\s*(?:\d{{4}}|{_YEAR_RANGE})\s*\)|\[\s*{_YEAR_RANGE}\s*\]|\[[a-f0-9]{{8}}\]"
    rf"|{_MEDIA_TAG}(?P<group>-[a-z][a-z0-9._-]*{_TRAILING_TAGS})?",
    re.I,
)
_EPISODE_NAME = r"(?:Episodes?|Eps?)"
_EPISODE_WORD = rf"(?:{_EPISODE_NAME}|E)(?![a-z])"
_EPISODE_PREFIX = rf"{_EPISODE_WORD}[.\s#:\uff1a]*"
_EPISODE_NUMBER = r"\d{1,6}"
_TOKEN_END = rf"(?=$|[\W_]|{_RANGE_SEPARATOR})"
# Distinguish fields from prose such as "The Episode of Dawn". Check the
# raw value before a wrapper or a technical number can disappear.
_EPISODE_FIELD = re.compile(
    rf"(?<![a-z0-9]){_EPISODE_NAME}\b(?=\s*(?:[^\w\s]|\d|(?:all|complete|specials?|unknown|tba|tbd|tbc|pending)\b|\w+\s*(?:$|[^\w\s])|$))",
    re.I,
)
_NUMERIC_FIELD = re.compile(rf"{_EPISODE_PREFIX}{_EPISODE_NUMBER}(?:v\d+)?(?!\.\d){_TOKEN_END}", re.I)
_TEXT_TAG = re.compile(r"\[([a-z0-9 ._'-]*)\]", re.I)
_TAG_COVERAGE = re.compile(rf"(?<![a-z0-9])(?:{_EPISODE_PREFIX}|Seasons?|[Sxv])?\d", re.I)
_TEXT_WRAPPER = re.compile(r"\([^()\d]*\)|\[[^\[\]\d]*\]")


def _without_metadata(label: str) -> str:
    # Remove technical numbers first. Group and language tags can then be
    # skipped without swallowing [04], [Ep04] or [Group-E04]. A group
    # name can itself contain embedded digits, as in [Subs4U].
    # A codec's -Group may precede more tags. Leave those tags for
    # independent inspection so [Ep04] still counts after -Group.
    label = _TECHNICAL.sub(lambda tag: tag["group"] if tag["group"] and _TAG_COVERAGE.search(tag["group"]) else " ", label)
    label = _TEXT_TAG.sub(lambda tag: tag[0] if _TAG_COVERAGE.search(tag[1]) else " ", label)
    # Remove nested language and media wrappers inside out. Any remaining
    # number may still indicate an episode or season.
    while True:
        label, removed = _TEXT_WRAPPER.subn(" ", label)
        if not removed:
            return label


_EXPLICIT_START = r"(?:S\d+|(?<![a-z0-9]))"
_ISOLATED_EPISODE = re.compile(rf"(?!{_YEAR})({_EPISODE_NUMBER})(?:v\d+)?", re.I)
# A compact "to" separator can end a season prefix, as in "S01to02-04".
_BARE_START = rf"(?:(?<![a-z0-9])|(?<=[^a-z]to))(?!{_YEAR})"
_RANGE_JOIN = rf"\s*{_RANGE_SEPARATOR}\s*(?:{_EPISODE_PREFIX}|(?!{_YEAR}))"
_RANGE_START = rf"(?:{_EPISODE_PREFIX})?{_EPISODE_NUMBER}(?:v\d+)?{_RANGE_JOIN}\d"
_SEASON_PREFIX = r"(?:S|Season(?:[ ._]*|-))"
_SEASON_NUMBER = r"\d{1,3}(?:v\d+)?"
_ORDINAL_SEASON = r"(?P<ordinal>\d{1,3})(?:st|nd|rd|th)[ ._-]*Season"
_SEASON_HEADING = re.compile(
    rf"(?<![a-z0-9])(?:{_ORDINAL_SEASON}(?={_SPACED_DASH})"
    rf"|{_SEASON_NUMBER}\s*{_RANGE_SEPARATOR}\s*{_SEASON_NUMBER}\s+Seasons\b"
    rf"|(?P<heading>Seasons?){_SPACED_DASH}(?=[(\[]?\d))",
    re.I,
)
_SEASON_START = rf"(?<![a-z0-9])(?:Seasons?|S)(?:[ ._:#]*|{_DASH})[(\[]?{_SEASON_NUMBER}{_TOKEN_END}"
_PRIOR_HEADING = re.compile(rf"(?:(?P<season>{_SEASON_START})|(?<![a-z0-9]){_YEAR})(?P<delimiter>[\])]*\s*{_RANGE_SEPARATOR}\s*)$", re.I)
# A skipped year or unsupported number must not leave a dangling delimiter.
_TITLE_DELIMITER = re.compile(rf"(?<![\d\s]){_SPACED_DASH}$")
# Consume a named season as one token, never the number after its dash.
# A leading number in "86 - 02-03" or "S01 - 02 - 02-03" belongs to
# the heading. Otherwise match the entire pair before considering singles.
_EPISODE_LABEL = re.compile(
    rf"(?P<season>{_SEASON_START})"
    rf"|(?P<heading>{_BARE_START}{_EPISODE_NUMBER}(?:v\d+)?)(?={_SPACED_DASH}{_RANGE_START})"
    rf"|(?:(?P<explicit>{_EXPLICIT_START}{_EPISODE_PREFIX})|{_BARE_START})"
    rf"(?P<first>{_EPISODE_NUMBER})(?:v\d+)?"
    rf"(?:{_RANGE_JOIN}(?P<last>{_EPISODE_NUMBER})(?:v\d+)?)?(?=$|[\W_]|[a-z]+\d)"
    rf"|{_EXPLICIT_START}{_EPISODE_WORD}(?=\D*\d)",
    re.I,
)
_CONTINUATION = re.compile(rf"\s*(?:{_RANGE_SEPARATOR}|[&/,]|\+(?!\s*(?:Specials|Extras)\b)|through\b|thru\b)", re.I)


def episode_ranges(label: str, *, allow_isolated_number: bool = True) -> Iterator[tuple[int, int, bool] | None]:
    """Yield ranges with a continuation flag, or None for unresolved episode text."""
    # Stripping a year or group can leave just a numeric title such as "86".
    if allow_isolated_number and (isolated := _ISOLATED_EPISODE.fullmatch(label.strip())):
        number = int(isolated[1])
        yield number, number, False
        return
    if any(not _NUMERIC_FIELD.match(label, field.start()) for field in _EPISODE_FIELD.finditer(label)):
        yield None
        return
    # Normalize "Seasons - 1-2" to "Seasons 1-2". Remove headings like
    # "2nd Season" and "1-2 Seasons" but keep their following episode dash.
    label = _without_metadata(label).strip()
    label = _SEASON_HEADING.sub(r"\g<heading> ", label)
    for episode in _EPISODE_LABEL.finditer(label):
        if episode["season"]:
            continue
        before = label[: episode.start()]
        if episode["heading"]:
            if before.strip() and not _PRIOR_HEADING.search(before):
                yield None
            continue
        first, last = episode["first"], episode["last"]
        if first is None:
            yield None
            continue
        if not last and not episode["explicit"]:
            if prior := _PRIOR_HEADING.search(before):
                if not prior["season"]:
                    continue
                # Compact season spans (S1-2, Season.01-02) are metadata.
                # Wrapped or spaced forms and a padded number after S01
                # could instead indicate a single episode.
                delimiter = prior["delimiter"]
                compact = len(delimiter) == 1
                named = prior["season"].lower().startswith("season")
                if delimiter.strip().lower() != "to" and (not compact or (not named and first.startswith("0"))):
                    yield None
                continue
            if not _TITLE_DELIMITER.search(before):
                continue
        tail = label[episode.end() :]
        yield int(first), int(last or first), bool(_CONTINUATION.match(tail) or re.search(r"\d", tail))


_SEASON_LABEL = re.compile(
    rf"(?<![a-z0-9])(?:{_ORDINAL_SEASON}"
    rf"|{_SEASON_PREFIX}(?P<number>\d{{1,3}})(?:E\d+)?"
    rf"|Seasons?)(?:v\d+)?{_TOKEN_END}",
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
