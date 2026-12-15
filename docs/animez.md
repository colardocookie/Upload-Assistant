# AnimeZ offline review

The standalone `prepare` and `verify` commands read local files only. The TrueNAS test build also offers AnimeZ through the normal tracker selector. See the setup below before selecting it for a real upload.

## Prepare a manual review

Select a record on AnimeZ yourself. Supply the internal anime ID, associated MyAnimeList ID, **AniDB main title**, year and format. Keep any parenthesized year that belongs to the main title. Use the following example with fictional IDs and a completed UA job under the state directory.

```sh
python -m src.trackers.animez prepare tmp/example --anime-id 42 --mal-id 123 --title "Example Show" --year 2026 --format TV --episodes 01-12
```

For a single episode, omit `--episodes` if UA already knows the number. For a pack, use an inclusive range within one season or cour. For movies, use `--format MOVIE` without episode numbers. The MAL ID must match the job. The internal AnimeZ ID and release coverage still need human confirmation.

| Scope | Preview behavior |
| --- | --- |
| Single | Add `--airing ongoing` for a running TV show. The preview rejects a TV single marked `--airing finished`. |
| Batch | A season pack defaults to Batch. For a catch-up pack, include every available episode. Check that the range is complete and the files are consistent. |
| Complete | Supply `--complete` only for an entire catalog entry. Movies default to Complete. Episode coverage stays in the preview but is omitted from the title. |

Use `--specials` only for pack specials sharing the same AniDB entry. Use `--extras` for eligible remux extras. Upload OVAs and ONAs separately. Never rename the original video files.

The JSON preview includes a suggested title, collection label, technical fields, manual checks, the base torrent and up to nine distinct captures from the job's main screenshot manifest. Screenshot names are relative to the job's `screenshots` folder. A null subtitle field means unknown. The tool avoids guessing RAW from missing subtitle data. Check the full English MediaInfo report for completeness and personal paths before sharing.

The preview supports MKV, MP4 and AVI video in private v1 torrents. OGG/OGM requires confirmation that no better version exists. It checks common progressive resolutions from 480p to 2160p and requires six to nine PNG/JPEG screenshots at source dimensions under 20 MB each. It checks recognized MediaInfo fields for codecs, bit depth and the 128 kb/s audio minimum with its WEB-DL exception. Verify embedded or standalone AC-3 compatibility for TrueHD. One representative MediaInfo report cannot establish consistency across a pack.

Disc structures, printed media, audiobooks and entries without matching MAL metadata are outside this tool's scope. The local 16 MiB torrent limit is a tool limit. The managed base torrent is a comparison reference and may contain a placeholder announce. **Do not upload or seed the UA base.**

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

If available, supply `--source` with the exact source tag and `--expected-hash` with the site's 40-character v1 info hash. Without them the tool checks for a nonempty source and reports the resulting hash. It cannot establish site provenance, account ownership or publication status. It compares torrent metadata, without reading the actual media or modifying either torrent.

The comparison permits changes to source and entropy. Other info fields, including ordered paths, lengths and pieces, must match. It conservatively requires canonical encoding and a single HTTPS announce on animez.to or a subdomain, without extra trackers or web seeds. If verification fails, review the original download and job selection before proceeding.

## Evidence and open questions

The [upload rules](https://animez.to/rules/upload-rules) mention a bot source tag via `/masters`. The [guide](https://animez.to/guides/how-to-create-and-upload-torrent) leaves the bot endpoint, authentication, and response schema unspecified. A [community uploader](https://github.com/jhnnr/zbrr/blob/fee8aa6b4d94eb169c8d7afa7ae218793d8f7d4b/src/animez_client.rs) uses forms and a final download. Its [rules mirror](https://github.com/jhnnr/zbrr/blob/fee8aa6b4d94eb169c8d7afa7ae218793d8f7d4b/UPLOAD_RULES.md) informed the local checks. Confirm the supported draft, image, publish and reconciliation workflow before enabling automation.

Staff also noted that some form fields use Tom Select. In the browser, inspect the original input or select element's `name` and its `element.tomselect.getValue()`. A multi-select can return an array. Compare those values with the matching `FormData.getAll(name)` entries to verify how the form sends them. Capture only the specific field names and option values needed for the mapping. [Tom Select API](https://tom-select.js.org/docs/api/)

## Inspect the member form without submitting

Open the AnimeZ upload form or an existing draft in your signed-in browser. Paste the contents of [`scripts/animez-form-inspector.js`](../scripts/animez-form-inspector.js) into the DevTools Console. The script prints JSON with the form path, field names, and the current and loaded option values for a fixed set of release fields. Sensitive fields contribute names and types only. The script reads the open page without sending any requests.

Tom Select can load additional options after you interact with a field. Open or search those controls normally and rerun the script to capture the loaded choices. An empty array means the script found no matching form. A publish response must be verified separately.

Run the inspector against simulated forms with `node --test tests/animez_form_inspector.test.cjs`.

## Test the upload adapter offline

```sh
python -m pytest -q tests/test_animez.py
```

The adapter in `src/trackers/AVISTAZ/animez.py` follows ExoticaZ's draft, image, publish and download sequence with the archived AnimeZ routes. It accepts an injected HTTP session, a reviewed AnimeZ catalog selection and explicit form values for resolution, rip type, collection and language IDs. Tests use `httpx.MockTransport` and fictional torrents. No account or client setup is needed for the tests.

After publication the adapter downloads the torrent through the same session, requires the site-added entropy field, and compares the payload against the exact candidate it submitted. It saves the original site bytes only after validation.

## Upload through the normal tracker selector

1. Put your AnimeZ cookie export at `/state/data/cookies/ANIMEZ.txt`. Set `TRACKERS["ANIMEZ"]["announce_url"]` to your personal AnimeZ announce URL in the UA config.
2. Select **AnimeZ** in the WebUI or use `--trackers ANIMEZ` with your release. UA matches the AnimeZ catalog using the release's MyAnimeList ID and searches for duplicates. If UA can't find the MAL ID during prep, set it with `--mal`.
3. Confirm the upload in UA. The adapter infers collection type, resolution, rip type, episode coverage, and language selections from the release. It uses the member form's values when those options are visible to UA. If multiple catalog entries match or an option can't be inferred, UA asks for it in the CLI or WebUI. AnimeZ requires six to nine distinct full-size screenshots; for season packs UA supplements `main` captures with episode captures (`FILE_*`) when needed, and otherwise captures any missing screenshots automatically when the local video is available.

UA previews and submits the same AnimeZ-formatted title when the information is available. If AnimeZ returns only a catalog or romanized name, UA automatically resolves the exact AniDB `type="main"` title using the catalog's AniDB ID (or an unambiguous MAL → AniDB mapping from ARM) against AniDB's daily `anime-titles.xml.gz` dump (cached locally for at least 24 hours). Only when no unambiguous AniDB main title can be resolved automatically does an interactive run ask you to confirm it before the confirmation preview (or you can override with `--answer animez.title="AniDB Main Title"`). When confirmation is still pending, or in `--debug` / unattended runs, UA displays a `[Provisional]` AnimeZ title in the preview and still blocks draft creation until the AniDB main title is confirmed. The formatter keeps years that belong to the AniDB title and uses Complete for a movie or when a finished entry's episode count matches the release. Use `--answer animez.specials=yes` or `--answer animez.extras=yes` when an eligible release includes those files.

A per-release JSON file is no longer used. For a dry run, add `--debug`. The live write sequence starts with an AnimeZ draft. If a write times out, check the existing draft or torrent before retrying. After a successful publish, UA downloads and verifies the finalized site torrent before adding it to the configured client.
