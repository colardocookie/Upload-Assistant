# AnimeZ review and experimental upload

The standalone `prepare` and `verify` commands read local files only. The TrueNAS build also offers an **experimental** member-form uploader. The adapter tests use simulated HTTP responses. The current live editor, publication payload and download behavior still need confirmation before unattended use.

## Prepare a manual review

Select a record on AnimeZ yourself. Supply the internal anime ID, associated MyAnimeList ID, **AniDB main title**, year and format. Keep any parenthesized year that belongs to the main title. Use the following example with fictional IDs and a completed UA job under the state directory.

```sh
python -m src.trackers.animez prepare tmp/example --anime-id 42 --mal-id 123 --title "Example Show" --year 2026 --format TV --episodes 01-12
```

For a single episode, omit `--episodes` if UA already knows the number. For a pack, UA looks for consecutive regular episode numbers in the filenames or an existing base torrent. If prompted, enter an inclusive range within one season or cour. You can enter `13` for a pack running from `01-13`. For a later batch, enter the actual range, such as `14-26`. A count never replaces a known later range. For movies, use `--format MOVIE` without episode numbers. The MAL ID must match the job. The internal AnimeZ ID and release coverage still need human confirmation.

| Scope | Preview behavior |
| --- | --- |
| Single | Add `--airing ongoing` for a running TV show. The preview rejects a TV single marked `--airing finished`. |
| Batch | A season pack defaults to Batch. For a catch-up pack, include every available episode. Check that the range is complete and the files are consistent. |
| Complete | Supply `--complete` only for an entire catalog entry. Movies default to Complete. Episode coverage stays in the preview but is omitted from the title. |

Use `--specials` only for pack specials sharing the same AniDB entry. Use `--extras` for eligible remux extras. Upload OVAs and ONAs separately. Never rename the original video files.

AnimeZ titles show `+ Special` for one special and `+ Specials` for two or more. Remux extras are counted separately. For example, a folder containing `S01E01` through `S01E13` plus `S01E10.5` keeps all 14 files and shows `+ Special` with regular episode coverage `01-13`. A half episode cannot fill a gap in the regular numbering.

Before creating a draft, the native uploader asks whether the detected specials belong to the same AniDB entry unless you already confirmed them with `--answer animez.specials=yes`. If a special belongs to a separate entry, decline and prepare the regular episodes as a separate pack.

The JSON preview includes a suggested title, collection label, technical fields, manual checks, the base torrent and up to nine distinct captures from the job's screenshot manifest. For packs the review can also use episode captures from `FILE_*` groups. It rejects invalid or incorrectly sized images and deduplicates by decoded pixels. Screenshot names are relative to the job's `screenshots` folder. A null subtitle field means unknown. The tool avoids guessing RAW from missing subtitle data. Check the full English MediaInfo report for completeness and personal paths before sharing.

The preview supports MKV, MP4 and AVI video in private v1 torrents. OGG/OGM requires confirmation that no better version exists. It checks common progressive resolutions from 480p to 2160p and requires six to nine PNG/JPEG screenshots at source dimensions under 20 MB each. It checks recognized MediaInfo fields for codecs, bit depth and the 128 kb/s audio minimum with its WEB-DL exception. Verify embedded or standalone AC-3 compatibility for TrueHD. One representative MediaInfo report cannot establish consistency across a pack.

The review counts regular videos separately from recognized specials and extras. The declared range must match the regular file count. Duplicate episode numbers, mixed seasons, out-of-range episodes and mismatched special or extra declarations block submission. Check the file lists in the preview, especially for unusual naming. Eligibility questions such as ambiguous episode labels, ongoing TV ownership, mixed containers and MediaInfo exceptions require interactive confirmation before a draft can be created. General reminders remain visible in the review.

UA checks each main audio track separately. For a track measuring at least 127 but less than 128 kb/s, UA accepts an explicit 128 kbps label in that track's own MediaInfo title. For example, a Japanese Opus track labeled 128 kbps can average 127.424 kb/s. A label on the English track alone does not qualify the Japanese track. A track below 127 kb/s still requires the WEB-DL exception.

Disc structures, printed media, audiobooks and entries without matching MAL metadata are outside this tool's scope. The local 16 MiB torrent limit is a tool limit. The managed base torrent is a comparison reference and may contain a placeholder announce. **Do not upload or seed the UA base.**

## Source and description

AnimeZ staff confirmed that a Blu-ray encode uses **BDRip**, even when UA lists the source as BluRay. A remux keeps **BluRay Remux**. AnimeZ reserves **BluRay** for original media with both `BDMV` and `CERTIFICATE` directories at the top level. If a saved rip type selects that disc option, clear the answer before uploading a video file.

Write AnimeZ release notes as plain text. When publishing, UA sends `<br>` for a line break and `<br><br>` for a blank line. It removes BBCode formatting and embedded images, keeps the group credit, and uploads screenshots separately. For a link to appear in the notes, include the URL as visible text. A saved WebUI edit takes precedence over inline notes. Clearing the notes leaves the group credit in place.

## Manual checks before submitting

- Check duplicates and group/resolution ownership on AnimeZ. For ongoing shows, confirm sequence, consent or transfer, and any applicable three-week lapse from episode availability. Finale exclusivity ends one week after the finale with finished status confirmed by AniDB or MAL.
- Confirm source quality, rights and embargoes. Review original audio, compatible tracks, subtitles, and eligibility for RAW or hardsubbed versions. Keep external subtitles out of the torrent.
- Credit the group in English release notes. Review the adult flag and screenshot content, including visible hardsubs where applicable. Use original uncropped captures without spoilers or prohibited imagery.
- Confirm connectability and capacity to seed for at least 24 of the first 48 hours or until three additional seeders exist.
- Follow the [upload guide](https://animez.to/guides/how-to-create-and-upload-torrent) to create a private torrent with your account announce and submit manually. Download the site's resulting torrent, compare it below, and have the client verify the files before seeding.

AnimeZ staff confirmed that the site adds entropy to avoid infohash collisions across trackers. Download the finalized `.torrent` with the uploader's signed-in session. The tracker requires an acknowledged download of that torrent before it lets a peer scrape it.

## Compare the downloaded torrent

Keep the original AnimeZ download private. Use the base path from the preview, relative to the release directory.

```sh
python -m src.trackers.animez verify tmp/example/BASE.torrent downloaded.torrent
```

If available, supply `--source` with the exact source tag and `--expected-hash` with the site's 40-character v1 info hash. By default it accepts `ANIMEZ` or `AnimeZ.to` (case insensitive) and reports the resulting hash. The finalized torrent must include a positive integer or nonblank byte string for entropy. It cannot establish site provenance, account ownership or publication status. It compares torrent metadata, without reading the actual media or modifying either torrent.

The comparison permits changes to source and entropy. Other info fields, including ordered paths, lengths and pieces, must match. It conservatively requires canonical encoding and a single personal HTTPS announce on animez.to or a subdomain, without extra trackers or web seeds. A website root is insufficient. A personal announce in the reference must match the download exactly. If verification fails, review the original download and job selection before proceeding.

## Evidence and open questions

The [upload rules](https://animez.to/rules/upload-rules) mention a bot source tag via `/masters`. The [guide](https://animez.to/guides/how-to-create-and-upload-torrent) leaves the bot endpoint, authentication, and response schema unspecified. A [community uploader](https://github.com/jhnnr/zbrr/blob/fee8aa6b4d94eb169c8d7afa7ae218793d8f7d4b/src/animez_client.rs) uses forms and a final download. Its [rules mirror](https://github.com/jhnnr/zbrr/blob/fee8aa6b4d94eb169c8d7afa7ae218793d8f7d4b/UPLOAD_RULES.md) informed the local checks. Confirm the supported draft, image, publish and reconciliation workflow before enabling automation.

Staff also noted that some form fields use Tom Select. In the browser, inspect the original input or select element's `name` and its `element.tomselect.getValue()`. A multi-select can return an array. Compare those values with the matching `FormData.getAll(name)` entries to verify how the form sends them. Capture only the specific field names and option values needed for the mapping. [Tom Select API](https://tom-select.js.org/docs/api/)

## Inspect the member form without submitting

Open the AnimeZ upload form or an existing draft in your signed-in browser. Paste the contents of [`scripts/animez-form-inspector.js`](../scripts/animez-form-inspector.js) into the DevTools Console. The script prints JSON with the form path, field names, and the current and loaded option values for a fixed set of release fields. Sensitive fields contribute names and types only. The script reads the open page without sending any requests.

Tom Select can load additional options after you interact with a field. Open or search those controls normally and rerun the script to capture the loaded choices. An empty array means the script found no matching form. A publish response must be verified separately.

Run the inspector against simulated forms with `node --test tests/animez_form_inspector.test.cjs`.

## Test the upload adapter offline

```sh
python -m pytest -q tests/test_animez.py tests/test_anidb_titles.py tests/test_upload_image_host_selection.py
```

The adapter in `src/trackers/AVISTAZ/animez.py` follows ExoticaZ's draft, image, publish and download sequence with the archived AnimeZ routes. It accepts an injected HTTP session, a reviewed AnimeZ catalog selection and explicit form values for resolution, rip type, collection and language IDs. Tests use `httpx.MockTransport` and fictional torrents. No account or client setup is needed for the tests.

After publication the adapter downloads the torrent through the same session, requires the site-added entropy field, and compares the payload against the exact candidate it submitted. It saves the original site bytes only after validation.

## Upload through the normal tracker selector

1. Put your AnimeZ cookie export at `/state/data/cookies/ANIMEZ.txt`. Set `TRACKERS["ANIMEZ"]["announce_url"]` to your personal AnimeZ announce URL in the UA config.
2. Select **AnimeZ** in the WebUI or use `--trackers ANIMEZ` with your release. UA matches the AnimeZ catalog using the release's MyAnimeList ID and searches for duplicates. If UA can't find the MAL ID during prep, set it with `--mal`.
3. Check the catalog entry, title, coverage and warnings before confirming. For a dry run use `--debug`. Debug uses a local provisional title and skips member-site writes. AnimeZ accepts local screenshots directly. UA applies `--trackers-remove` to the explicit or default tracker list before checking image host credentials. No external image host is required when only AnimeZ remains.
4. UA checks the torrent listing for the selected AnimeZ entry, including additional pages. A matching complete release from the same group at the same resolution and rip type blocks the upload. If UA cannot verify the listing or finds new conflicts before drafting, it stops for a fresh check. The title screen shows release-specific warnings. The full checklist stays in the review details.

   Review potential duplicates even if an existing name lacks a season, source or resolution. UA merges results by torrent ID and checks again after a scheduled wait and before creating a draft. Overlap, inconsistent episode data or uncertain group ownership requires review. A generic duplicate override cannot approve it unattended.

### What the confirmation covers

UA treats `--answer animez.entry=2` as catalog ID 2. The review binds the selected catalog record, MAL ID, catalog AniDB ID when present, exact main title and coverage. A changed catalog record requires a fresh review. UA checks the release files again if inputs change. Movies default to Complete. A finished TV pack qualifies for Complete when its coverage starts at episode 1 and reaches the catalog count. The season in the torrent folder and filenames must agree with the claimed season. Use `--answer animez.specials=yes` or `--answer animez.extras=yes` only for eligible files.

For numbered seasons, UA matches the season before looking up the AniDB main title. If ARM has no MAL mapping to AniDB, UA can use the AniList ID from the same season and MAL entry. Conflicting mappings still require review. A year already in the AniDB title stays in place. For example, a complete season named `Kami no Tou (2024)` keeps that name. A batch covering episodes 1 through 26 displays `Kami no Tou (2024) - 01-26` before any release tags.

If the catalog and AniDB lookup cannot supply the exact `type="main"` title, confirm it interactively or supply `--answer animez.title="AniDB Main Title"`. Saved title answers are scoped to the selected identity. A provisional title cannot be submitted.

AniDB dump refreshes share a lock and persisted attempt time across sessions. The download has a 45-second deadline, a 16 MiB transfer limit and a 32 MiB expanded limit. Successful refreshes are spaced at least 24 hours apart. Failed refreshes retain stale titles and start an hour-long cooldown. Clearing cached titles preserves refresh timing. Disabled caching, a disabled provider or zero TTL skips the daily dump. A read-only cache can supply existing titles without starting a refresh.

UA requires six to nine distinct local PNG/JPEG captures. Imported URLs do not count. When possible, UA captures the missing number from the local video, then validates the result again.

UA reads subtitle languages from MediaInfo and fills the draft editor's subtitle IDs automatically. It prefers exact regional and script matches, such as Brazilian Portuguese for `pt-BR`, and uses the general language when the editor only lists that choice. Repeated tracks share one selection. UA treats `enm` as an English alternative when the title identifies English or an English track accompanies it, unless the title explicitly says Middle English. If no unique choice exists, UA stops before publication and names the unresolved language. It never asks for subtitle IDs.

Valid explicit language and resolution answers take precedence over inference. UA checks `[English Dubbed]`, `[Dual Audio]` and `[Multi Audio]` against the selected audio tracks. English subtitles affect `[RAW]` eligibility only. Unknown subtitle data does not imply `[RAW]`. If the selected languages contradict the reviewed title or the format conflicts with the catalog, correct the selection and review the release again.

### Drafts, recovery and client handoff

The uploader expects an authenticated editor for the draft ID and uses its field names, including `audio_language_ids` and `subtitle_language_ids`. The editor must provide its own format, resolution, rip type, collection, audio and subtitle controls. A delete form or incomplete editor stops publication. JavaScript-loaded controls may require a manual form value. The adapter retains screenshot IDs and repeats them for an advertised `screenshot_ids`, `screenshots` or `image_ids` field. Otherwise it assumes the upload attached them to the draft. **The live field names, attachment behavior, publish response and finalized source and entropy formats remain unverified.** Use the read-only inspector above to compare the live controls.

Before the first write UA reserves `animez-workflow.json` in the release directory. An ordinary retry is safe only before that point. The WebUI excludes uncertain AnimeZ writes from Retry and Retry All, even when the draft ID is missing. If interrupted, check the member site and reconcile the existing draft or torrent before any further submission. Keep the job and its marker until reconciliation.

| State | Meaning |
| --- | --- |
| `draft_attempted` or `draft_uncertain` | A draft may exist even without a returned ID. |
| `draft_created` | UA has the draft ID. Check its editor and attachments. |
| `publish_uncertain` | Check whether the draft has already been published. |
| `published_pending_download` | Publication succeeded. Obtain and verify the finalized torrent. |
| `finalized_verified` | The downloaded torrent matched the submitted payload and personal announce. Check client handoff and seeding separately. |

Only verified site bytes go to the client. UA distinguishes an acknowledged add, a torrent already present in the client and a copy delivered to a watch folder. Check seeding separately.

Manual archives and Filebrowser shares exclude release logs, metadata snapshots and the workflow marker. UA keeps client lookup comments out of saved release metadata.
