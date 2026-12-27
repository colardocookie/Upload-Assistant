"""AnimeZ uses catalog entries and absolute episode ranges instead of scene names."""

import re
from collections.abc import Sequence
from typing import Any, cast

from src.animez_labels import episode_ranges, release_group
from src.dupe_checking import DupeEntry, DupeInput
from src.meta import Meta
from src.slot_rules.models import SlotDecision, Verdict
from src.slot_rules.pages import TRANSCRIBED


class _AnimeZEntry(DupeEntry, total=False):
    # Subsequent duplicate checks parse the original display name again.
    title: str


def _number(value: object) -> int | None:
    return int(str(value)) if re.fullmatch(r"\d{1,9}", str(value)) else None


def _label(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("name") or value.get("label")
    return str(value or "").strip()


def evidence(row: dict[str, Any]) -> DupeEntry:
    name = str(row.get("name") or row.get("release_name") or row.get("title") or "")
    resolution = re.search(r"\b(2160|1080|720|576|480)p?\b", _label(row.get("resolution") or row.get("res")), re.I) or re.search(r"\b(2160|1080|720|576|480)p\b", name, re.I)
    group = _label(row.get("release_group")) or _label(row.get("group")) or release_group(name)
    collection = _label(row.get("collection_type") or row.get("collection"))
    start = _number(row.get("episode_start"))
    end = _number(row.get("episode_end"))
    # Catalog bounds are often only partially populated. Keep conflicting
    # evidence across normalization, even when the resulting range looks valid.
    uncertain = bool(row.get("coverage_uncertain"))
    for key, bound in (("episode_start", start), ("episode_end", end)):
        if bound is None and row.get(key) not in (None, ""):
            uncertain = True
    # The series title can also be the display name on a later pass through
    # evidence(). No catalog text field proves coverage with just a number.
    title = _label(row.get("title"))
    keep_title = False
    for label in (row.get("name"), row.get("title"), row.get("release_name")):
        if not isinstance(label, str):
            continue
        # A confirmed numeric title in "86 - 02" is not a range endpoint.
        # Require a boundary so "8" cannot suppress a reversed "86 - 02".
        if title and title[-1].isdigit() and label.startswith(title) and re.match(r"[\s_[(]", label[len(title) :]):
            keep_title |= label == name
            label = "Title" + label[len(title) :]
        for coverage in episode_ranges(label, allow_isolated_number=False):
            if coverage is None:
                uncertain = True
                continue
            first, last, continuation = coverage
            uncertain |= continuation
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
    result: _AnimeZEntry = {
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
    if keep_title:
        result["title"] = title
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
