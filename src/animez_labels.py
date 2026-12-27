"""Parse coverage in AnimeZ catalog labels and torrent path components."""

import re
from collections.abc import Iterator

_PUNCTUATION = str.maketrans(
    "\u3010\u3011\uff3b\uff3d\u300c\u300d\u300e\u300f\u3014\u3015\u3008\u3009\u300a\u300b\uff08\uff09\uff0b\uff06\uff0c\uff0d\uff5e\uff1a",
    "[][][][][][][]()+&,-~:",
)
_DASH = r"[-\u2010-\u2015\u2212~\u301c]"
_SPACED_DASH = rf"\s+{_DASH}\s+"
_RANGE_SEPARATOR = rf"(?:{_DASH}|(?:to|through|thru)(?=\s|E|\d|$))"
_YEAR = r"(?:19|20)\d{2}(?!\d)"
_CHANNELS = r"(?:\d+(?:\.\d+)?ch|2\.0|[57]\.1)"
_AUDIO = r"(?:AAC|FLAC|DD[P+]?|(?:E-?)?AC-?3|Opus|DTS(?:-HD(?:\s+MA)?)?|TrueHD|MP3)"
_MEDIA_TAG = (
    r"(?<![a-z0-9])(?:"
    r"\d{3,4}[pi]|\d{3,4}\s*[x\u00d7]\s*\d{3,4}[pi]?|4K|(?:8|10|12)[\s-]?bit|Hi10P|Hi444PP"
    r"|[xh]\.?26[45]|AVC|HEVC|AV1|VC-?1|MPEG-?2|VP9"
    rf"|{_AUDIO}(?:\s*{_CHANNELS})?|{_CHANNELS}"
    r"|HDR(?:10\+?)?|DV|DoVi|HLG"
    r"|WEB(?:-?DL|Rip)|Blu-?Ray|BD(?:Rip|MV)?|DVD(?:Rip)?|HDTV|REMUX"
    r")(?![a-z0-9])"
)
_TRAILING_TAGS = rf"(?=(?:\s*(?:\[[^\[\]]*\]|\([^()]*\)|(?>{_MEDIA_TAG})))*\s*$)"
_YEAR_RANGE = rf"{_YEAR}\s*{_RANGE_SEPARATOR}\s*(?:{_YEAR}|\d{{2}})"
_TECHNICAL = re.compile(
    rf"\(\s*(?:{_YEAR}|{_YEAR_RANGE})\s*\)|\[\s*(?:{_YEAR}|{_YEAR_RANGE}|[a-f0-9]{{8}}|v\d+)\s*\]"
    rf"|{_MEDIA_TAG}(?P<group>-[a-z][a-z0-9._-]*{_TRAILING_TAGS})?",
    re.I,
)
_EPISODE_NAME = r"(?:Episodes?|Eps?)"
_EPISODE_WORD = rf"(?:{_EPISODE_NAME}|E|\u7b2c)(?![a-z])"
_EPISODE_PREFIX = rf"{_EPISODE_WORD}[._\s#:]*"
_EPISODE_NUMBER = r"\d{1,6}"
_EPISODE_SUFFIX = r"(?:END|FIN(?:AL)?|\u8a71|\u96c6)"
_TOKEN_END = rf"(?=$|[\W_]|{_RANGE_SEPARATOR})"
_EPISODE_FIELD = re.compile(rf"(?<![a-z0-9]){_EPISODE_NAME}(?![a-z0-9])", re.I)
_TITLE_PHRASE = re.compile(
    r"(?:Episode\s+of|^Episodes\s+(?:in|of))\s+"
    r"(?!(?i:not|to|tba|tbc|tbd|unknown|all|complete|pending|unavailable|missing|coming|ongoing|specials?)\b)[A-Z]\w*"
)
_NUMERIC_FIELD = re.compile(rf"{_EPISODE_PREFIX}{_EPISODE_NUMBER}(?:v\d+)?{_EPISODE_SUFFIX}?(?!\.\d){_TOKEN_END}", re.I)
_TEXT_TAG = re.compile(r"\[\s*([a-z][a-z0-9 ._'-]*)\]", re.I)
_EMBEDDED_COVERAGE = re.compile(rf"(?<![a-z0-9])(?:{_EPISODE_PREFIX}-?|Seasons?[ ._-]*|[Sxv])\d|(?<![a-z0-9-])\d|-\d+[a-z]", re.I)
_TEXT_WRAPPER = re.compile(r"\([^()\d]*\)|\[[^\[\]\d]*\]")
_RANGE_BEFORE_TAG = re.compile(rf"\d\s*{_RANGE_SEPARATOR}\s*$", re.I)
_RELEASE_TAG = re.compile(
    r"(?<![a-z0-9])(?:raws?|(?:dual|multi|eng(?:lish)?|jpn|japanese)[ ._-]*(?:audio|sub(?:title)?s?|dub(?:bed)?)?"
    r"|(?:soft|hard)?sub(?:title)?s?|subbed|dub(?:bed)?|uncensored|censored|repack|proper|remastered|web|u?hd|sd|complete|batch|single|specials?|extras?|final|end)(?![a-z0-9])",
    re.I,
)


def release_group(label: str) -> str | None:
    """Infer ownership only when all plausible group tags agree."""
    group = None
    for tag in re.finditer(r"\[([^\[\]]+)\]", label.translate(_PUNCTUATION)):
        candidate = tag[1].strip()
        remaining = _RELEASE_TAG.sub(" ", _TECHNICAL.sub(" ", tag[0]))
        if not any(char.isalnum() for char in remaining):
            continue
        # A numeric fragment in a name like Team-2 does not establish coverage.
        if candidate.isdecimal() or _EPISODE_LABEL.fullmatch(candidate) or _SEASON_LABEL.fullmatch(candidate):
            continue
        if (season := _SEASON_LABEL.match(candidate)) and _SEASON_CONTINUATION.fullmatch(candidate, season.end()):
            continue
        if group is None:
            group = candidate
        elif group.casefold() != candidate.casefold():
            return None
    return group


def _unresolved_field(label: str) -> bool:
    # Inspect wrappers before metadata stripping. Only allow clear title
    # phrases such as "The Episode of Dawn" or "Episodes in Time".
    for field in _EPISODE_FIELD.finditer(label):
        if _NUMERIC_FIELD.match(label, field.start()):
            continue
        if label[: field.start()].rstrip().endswith(("[", "(")) or not _TITLE_PHRASE.match(label, field.start()):
            return True
    return False


def _contains_coverage(tag: str) -> bool:
    return bool(_EMBEDDED_COVERAGE.search(tag) or _NUMERIC_RANGE.search(tag))


def _without_metadata(label: str) -> str:
    # Remove technical numbers first. Group and language tags can then be
    # skipped without swallowing [04], [Ep04] or [Group-E04]. A group
    # name can itself contain embedded digits, as in [Subs4U].
    # A codec's -Group may precede more tags. Leave those tags for
    # independent inspection so [Ep04] still counts after -Group.
    parts: list[str] = []
    start = 0
    for tag in _TECHNICAL.finditer(label):
        gap = label[start : tag.start()]
        parts.append(gap)
        # An apparent channel count or bit depth can be a malformed range
        # endpoint ("02-04ch"). Keep it for the unresolved-range check.
        if tag[0][0].isdigit() and _RANGE_BEFORE_TAG.search(gap):
            parts.append(tag[0])
        else:
            parts.append(tag["group"] if tag["group"] and _contains_coverage(tag["group"]) else " ")
        start = tag.end()
    parts.append(label[start:])
    label = "".join(parts)
    label = _TEXT_TAG.sub(lambda tag: tag[0] if _contains_coverage(tag[1]) else " ", label)
    # Remove nested language and media wrappers inside out. Any remaining
    # number may still indicate an episode or season.
    while True:
        label, removed = _TEXT_WRAPPER.subn(" ", label)
        if not removed:
            return label


_EXPLICIT_START = r"(?:S\d+|(?<![a-z0-9]))"
_ISOLATED_EPISODE = re.compile(rf"(?!{_YEAR})({_EPISODE_NUMBER})(?:v\d+)?", re.I)
# A compact separator can end a season prefix, as in "S01to02-04".
_BARE_START = rf"(?:(?<![a-z0-9])|(?<=[^a-z]to)|(?<=[^a-z]thru)|(?<=[^a-z]through))(?!{_YEAR})"
_RANGE_JOIN = rf"\s*{_RANGE_SEPARATOR}\s*(?:{_EPISODE_PREFIX}|(?!{_YEAR}))"
_RANGE_START = rf"(?:{_EPISODE_PREFIX})?{_EPISODE_NUMBER}(?:v\d+)?{_EPISODE_SUFFIX}?{_RANGE_JOIN}\d"
# Leave four-digit non-years such as [0004] wrapped for manual review.
_BRACKETED_RANGE = re.compile(rf"\[\s*(\d{{1,3}})\s*\]\s*({_RANGE_SEPARATOR})\s*\[\s*(\d{{1,3}})\s*\]", re.I)
_SEASON_PREFIX = r"(?:S|Season(?:[ ._]*|-))"
_SEASON_NUMBER = r"\d{1,3}(?:v\d+)?"
_ORDINAL_SEASON = r"(?P<ordinal>\d{1,3})(?:st|nd|rd|th)[ ._-]*Season"
_SEASON_HEADING = re.compile(
    rf"(?<![a-z0-9])(?:{_ORDINAL_SEASON}"
    rf"|{_SEASON_NUMBER}\s*{_RANGE_SEPARATOR}\s*{_SEASON_NUMBER}\s+Seasons\b"
    rf"|(?P<heading>Seasons?){_SPACED_DASH}(?=[(\[]?\d))",
    re.I,
)
_SEASON_START = rf"(?<![a-z0-9])(?:Seasons?|S)(?:[ ._:#]*|{_DASH})[(\[]?{_SEASON_NUMBER}{_TOKEN_END}"
_PRIOR_HEADING = re.compile(rf"(?:(?P<season>{_SEASON_START})|(?<![a-z0-9]){_YEAR})(?P<delimiter>(?(season)[\])]*)\s*{_RANGE_SEPARATOR}\s*)$", re.I)
# A skipped year or unsupported number must not leave a dangling delimiter.
_TITLE_DELIMITER = re.compile(rf"(?<![\d\s]){_SPACED_DASH}$")
# Consume a named season as one token, never the number after its dash.
# A leading number in "86 - 02-03" or "S01 - 02 - 02-03" belongs to
# the heading. Otherwise match the entire pair before considering singles.
_EPISODE_LABEL = re.compile(
    rf"(?P<season>{_SEASON_START})"
    rf"|(?P<year>(?<![a-z0-9]){_YEAR}(?=$|[\W_]))"
    rf"|(?P<heading>{_BARE_START}{_EPISODE_NUMBER}(?:v\d+)?)(?={_SPACED_DASH}{_RANGE_START})"
    rf"|(?:(?P<explicit>{_EXPLICIT_START}{_EPISODE_PREFIX}|(?<![a-z0-9])\d{{1,3}}x)|{_BARE_START})"
    rf"(?P<first>{_EPISODE_NUMBER})(?:v\d+)?(?P<suffix>{_EPISODE_SUFFIX})?"
    rf"(?:{_RANGE_JOIN}(?P<last>{_EPISODE_NUMBER})(?:v\d+)?{_EPISODE_SUFFIX}?(?=$|[\W_])"
    rf"|(?=$|[\W_]|[a-z]+\d))"
    rf"|{_EXPLICIT_START}{_EPISODE_WORD}(?=\D*\d)",
    re.I,
)
_CONTINUATION = re.compile(rf"\s*(?:{_RANGE_SEPARATOR}|[&/,]|\+(?!\s*(?:Specials|Extras)\b)|through\b|thru\b)", re.I)
# Look ahead so overlapping pairs in "S01-02-04..." are checked independently.
_NUMERIC_RANGE = re.compile(rf"(?<!\d)(?!{_YEAR})\d+(?:v\d+)?{_EPISODE_SUFFIX}?(?={_RANGE_JOIN}\d)", re.I)
_LEADING_TAGS = re.compile(r"\s*(?:(?:\[[^\[\]]*\]|\([^()]*\))\s*)*")


def mask_series_title(label: str, title: str) -> str | None:
    """Mask only an unmarked title number, preserving all other evidence."""
    label = label.translate(_PUNCTUATION)
    title = title.translate(_PUNCTUATION)
    prefix = _LEADING_TAGS.match(label)
    start = prefix.end() if prefix else 0
    end = start + len(title)
    # Neither a partial match ("8" in "86") nor a compact range ("86-02")
    # proves that the first number belongs to the title.
    if not label.startswith(title, start) or not re.match(r"[\s_[(]", label[end:]):
        return None
    # A catalog title may itself be a release label ("Example - 04",
    # "Episode 04", "Example 06-02"). Do not hide those episodes.
    for token in _EPISODE_LABEL.finditer(title):
        if (
            token.end() == len(title)
            and (token["first"] or token["year"])
            and not token["explicit"]
            and not token["last"]
            and not _TITLE_DELIMITER.search(title[: token.start()])
        ):
            return label[: start + token.start()] + "Title" + label[end:]
    return None


def episode_ranges(label: str, *, allow_isolated_number: bool = True) -> Iterator[tuple[int, int, bool] | None]:
    """Yield ranges with a continuation flag, or None for unresolved episode text."""
    label = label.translate(_PUNCTUATION)
    # Stripping a year or group can leave just a numeric title such as "86".
    if allow_isolated_number and (isolated := _ISOLATED_EPISODE.fullmatch(label.strip())):
        number = int(isolated[1])
        yield number, number, False
        return
    if _unresolved_field(label):
        yield None
        return
    # Normalize "Seasons - 1-2" to "Seasons 1-2". Remove headings like
    # "2nd Season" and "1-2 Seasons" but keep their following episode dash.
    label = _without_metadata(label).strip()
    label = _SEASON_HEADING.sub(r"\g<heading> ", label)
    label = _BRACKETED_RANGE.sub(r"\1 \2 \3", label)
    # A partial or unknown numeric format must never silently disappear.
    # Track digits independently of range starts, including between matches.
    digits = {index for index, char in enumerate(label) if char.isdecimal()}
    unparsed = {pair.start() for pair in _NUMERIC_RANGE.finditer(label)}
    has_episode = False
    for episode in _EPISODE_LABEL.finditer(label):
        digits.difference_update(range(*episode.span()))
        if episode["season"] or episode["heading"]:
            unparsed.difference_update(range(*episode.span()))
        if episode["season"] or episode["year"]:
            continue
        before = label[: episode.start()]
        if episode["heading"]:
            if before.strip() and not _PRIOR_HEADING.search(before):
                yield None
            continue
        first, last = episode["first"], episode["last"]
        if first is None:
            if not _TITLE_PHRASE.match(label, episode.start()):
                yield None
            continue
        if last:
            unparsed.discard(episode.start("first"))
        elif episode.start("first") in unparsed:
            # The other endpoint failed its boundary check. Never substitute
            # the first operand as an isolated episode for the malformed pair.
            continue
        if not last and not episode["explicit"] and episode["suffix"] not in ("\u8a71", "\u96c6"):
            if prior := _PRIOR_HEADING.search(before):
                if not prior["season"]:
                    continue
                # Compact season spans (S1-2, Season.01-02) are metadata.
                # Wrapped or spaced forms and a padded number after S01
                # could instead indicate a single episode.
                delimiter = prior["delimiter"]
                compact = len(delimiter) == 1
                named = prior["season"].lower().startswith("season")
                if delimiter.strip().lower() not in {"to", "through", "thru"} and (not compact or (not named and first.startswith("0"))):
                    yield None
                continue
            if not _TITLE_DELIMITER.search(before):
                # A leading number may be a series title. An extra operand
                # after a plus is already covered by the continuation flag.
                if before.strip() and not (has_episode and before.rstrip().endswith("+")):
                    yield None
                continue
        tail = label[episode.end() :]
        has_episode = True
        yield int(first), int(last or first), bool(_CONTINUATION.match(tail) or re.search(r"\d", tail))
    if unparsed or digits:
        yield None


_SEASON_LABEL = re.compile(
    rf"(?<![a-z0-9])(?:{_ORDINAL_SEASON}"
    rf"|{_SEASON_PREFIX}(?P<number>\d{{1,3}})(?:E\d+)?"
    rf"|Seasons?)(?:v\d+)?{_TOKEN_END}",
    re.I,
)
_SEASON_CONTINUATION = re.compile(rf"[\s._\])]*(?:{_DASH}|[,:&+]|to|through|thru|and\b)[\s._\[(]*(?:{_SEASON_PREFIX})?\d{{1,3}}(?:v\d+)?(?=[\W_]|$)", re.I)


def _season_suffix(suffix: str) -> str:
    # Skip balanced wrappers only before the delimiter. Preserve the operand
    # in "+ [02]". season_labels still scans the original text for seasons
    # inside each wrapper, including nested ones.
    closing: list[str] = []
    start = 0
    for index, char in enumerate(suffix):
        if char in "([":
            if _SEASON_CONTINUATION.match(suffix, index + 1):
                return suffix[index + 1 :]
            closing.append(")" if char == "(" else "]")
        elif closing:
            if char in ")]":
                if char != closing.pop():
                    break
                if not closing:
                    start = index + 1
        elif not char.isspace() and char not in "._])":
            break
    return suffix[start:]


def season_labels(component: str, *, filename: bool) -> Iterator[int | None]:
    """Yield explicit seasons and flag ambiguous or multi-season labels with None."""
    component = component.translate(_PUNCTUATION)
    for label in _SEASON_LABEL.finditer(component):
        value = label["ordinal"] or label["number"]
        yield int(value) if value else None
        suffix = _season_suffix(_without_metadata(component[label.end() :]))
        # In a filename, the spaced dash in "2nd Season - 01" introduces
        # an episode. In a directory it can introduce another season.
        if filename and re.match(r"\s+-\s+\d", suffix):
            continue
        if _SEASON_CONTINUATION.match(suffix):
            yield None
