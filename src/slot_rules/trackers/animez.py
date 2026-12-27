"""AnimeZ uses catalog entries and absolute episode ranges instead of scene names."""

import re
from collections.abc import Sequence
from typing import Any, cast

from src.dupe_checking import DupeEntry, DupeInput
from src.meta import Meta
from src.slot_rules.models import SlotDecision, Verdict
from src.slot_rules.pages import TRANSCRIBED


def _number(value: object) -> int | None:
    return int(str(value)) if re.fullmatch(r"\d{1,9}", str(value)) else None


def _label(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("name") or value.get("label")
    return str(value or "").strip()


def evidence(row: dict[str, Any]) -> DupeEntry:
    name = str(row.get("name") or row.get("title") or "")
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
    if start is None and end is None:
        # A year may belong to the AniDB title and precede the episode.
        episode = re.search(r"(?:\s-\s|S\d+E)(\d{1,6})(?:-E?(\d{1,6}))?(?=\s|$|\[)", name, re.I)
        if episode:
            start, end = int(episode[1]), int(episode[2] or episode[1])
    if end is None and collection.lower() not in {"batch", "complete"}:
        end = start
    return {
        "name": name,
        "anime_id": _number(row.get("anime_id")),
        "res": f"{resolution[1]}p" if resolution else None,
        "group": group or None,
        "collection": collection or None,
        "episode_start": start,
        "episode_end": end,
    }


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
        if (entry.get("collection") or "").lower() == "complete":
            # A complete collection occupies the entire catalog entry.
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
