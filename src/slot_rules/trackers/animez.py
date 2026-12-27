"""AnimeZ uses catalog entries and absolute episode ranges instead of scene names."""

import re
from collections.abc import Sequence
from typing import Any, cast

from src.dupe_checking import DupeEntry, DupeInput
from src.meta import Meta
from src.slot_rules.models import SlotDecision, Verdict
from src.slot_rules.pages import TRANSCRIBED

_RANGE_SEPARATOR = r"(?:[-\u2010-\u2015\u2212~\uff5e\u301c]|to(?=\s|E?\d|$))"
_EPISODE_LABEL = re.compile(
    rf"(?:\s-\s+E?|S\d+E|\bE)(\d{{1,6}})(?:v\d+)?(?:\s*{_RANGE_SEPARATOR}\s*E?(\d{{1,6}})(?:v\d+)?)?(?=$|[\W_]|[a-z]+\d)",
    re.I,
)
_RELEASE_METADATA = re.compile(
    r"\(\d{4}\)|\[(?:HDR10\+?|DV|HLG|\d{3,4}p|10-bit|Dual Audio|Multi Audio|English Dubbed|RAW)\]"
    r"|\[(?!(?:Ep(?:isode)?s?|E|S|x|v)[._-]?\d)[a-z][\w.-]*\]"
    r"|\b(?:\d{3,4}p|[xh]\.?26[45])\b",
    re.I,
)


def _unparsed_continuation(tail: str) -> bool:
    # Metadata can interrupt an episode list. Keep bracketed episode labels
    # and inspect the entire remainder, including anything after a group tag.
    continuation = _RELEASE_METADATA.sub(" ", tail)
    return bool(re.match(rf"\s*(?:{_RANGE_SEPARATOR}|[&/,]|\+(?!\s*(?:Specials|Extras)\b)|through\b|thru\b)", continuation, re.I) or re.search(r"\d", continuation))


def _number(value: object) -> int | None:
    return int(str(value)) if re.fullmatch(r"\d{1,9}", str(value)) else None


def _label(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("name") or value.get("label")
    return str(value or "").strip()


def evidence(row: dict[str, Any]) -> DupeEntry:
    name = str(row.get("name") or row.get("release_name") or row.get("title") or "")
    resolution = re.search(r"\b(2160|1080|720|576|480)p?\b", _label(row.get("resolution") or row.get("res")), re.I) or re.search(r"\b(2160|1080|720|576|480)p\b", name, re.I)
    group = _label(row.get("release_group") or row.get("group"))
    if (
        not group
        and (tag := re.search(r"\[([^\]]+)\]", name))
        and tag[1].casefold() not in {"raw", "dual audio", "multi audio", "english dubbed", "hevc", "10-bit", "hdr10", "hdr10+"}
    ):
        group = tag[1]
    collection = _label(row.get("collection_type") or row.get("collection"))
    start = _number(row.get("episode_start"))
    end = _number(row.get("episode_end"))
    # Catalog bounds are often only partially populated. Keep conflicting
    # evidence across normalization, even when the resulting range looks valid.
    uncertain = bool(row.get("coverage_uncertain"))
    for key, bound in (("episode_start", start), ("episode_end", end)):
        if bound is None and row.get(key) not in (None, ""):
            uncertain = True
    for label in (name, row.get("title"), row.get("release_name")):
        if not isinstance(label, str):
            continue
        for episode in _EPISODE_LABEL.finditer(label):
            first, last = int(episode[1]), int(episode[2] or episode[1])
            uncertain |= _unparsed_continuation(label[episode.end() :])
            if first != last and (start is None) != (end is None):
                uncertain = True
            uncertain |= first > last or start not in (None, first) or end not in (None, last)
            start = min(first, start) if start is not None else first
            end = max(last, end) if end is not None else last
    if collection.lower() == "single":
        if end is None:
            end = start
        uncertain |= start != end
    if collection.lower() == "batch" and start == end:
        uncertain = True
    result: DupeEntry = {
        "name": name,
        "anime_id": _number(row.get("anime_id")),
        "res": f"{resolution[1]}p" if resolution else None,
        "group": group or None,
        "collection": collection or None,
        "episode_start": start,
        "episode_end": end,
    }
    if uncertain:
        result["coverage_uncertain"] = True
    return result


def conflicts(dupes: Sequence[DupeInput], meta: Meta) -> list[DupeEntry]:
    selection = meta.animez_review.get("selection", {})
    selected = _number(selection.get("anime_id") or meta.answers.get("animez.entry") or meta.manual_answers.get("animez.entry"))
    coverage = selection.get("episodes") or meta.answers.get("animez.episodes") or meta.manual_answers.get("animez.episodes") or meta.episode
    match = re.fullmatch(r"E?(\d+)(?:-E?(\d+))?", coverage or "", re.I)
    start = int(match[1]) if match else meta.episode_int or None
    end = int(match[2]) if match and match[2] else start if not meta.tv_pack else None
    results: list[DupeEntry] = []
    for item in dupes:
        row = {"name": item} if isinstance(item, str) else dict(item)
        entry = cast(DupeEntry, {**row, **evidence(row)})
        if selected and entry.get("anime_id") and selected != entry["anime_id"]:
            continue
        first, last = entry.get("episode_start"), entry.get("episode_end")
        known = start is not None and end is not None and start <= end and first is not None and last is not None and first <= last
        if entry.get("coverage_uncertain") or (entry.get("collection") or "").lower() == "complete":
            # Never discard a complete collection or contradictory evidence as disjoint.
            known = False
        same_group = bool(entry.get("group")) and (entry.get("group") or "").casefold() == (meta.tag or "").removeprefix("-").strip("[]").casefold()
        same_resolution = entry.get("res") == meta.resolution
        if meta.category != "MOVIE" and known and first is not None and last is not None and start is not None and end is not None and (last < start or first > end):
            # A prior episode can establish ongoing group/resolution exclusivity.
            if last < start and not meta.tv_pack and (same_group or not entry.get("group") or not meta.tag) and (same_resolution or not entry.get("res")):
                entry["needs_review"] = True
            else:
                continue
        else:
            entry["needs_review"] = bool(not entry.get("anime_id") or not same_resolution or not same_group or (meta.category != "MOVIE" and not known))
        results.append(entry)
    return results


def decision(dupes: Sequence[DupeInput], meta: Meta) -> SlotDecision | None:
    matches = conflicts(dupes, meta)
    if not matches:
        return None
    block = any(not entry.get("needs_review") for entry in matches)
    return SlotDecision(
        Verdict.BLOCK if block else Verdict.REVIEW,
        "Matching AnimeZ coverage, group and resolution." if block else "Check AnimeZ episode coverage and group/resolution ownership.",
        "ANIMEZ",
        TRANSCRIBED,
        conflicts=[dict(entry) for entry in matches],
        rules_url="https://animez.to/rules/upload-rules",
    )
