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

## Try the native tracker in the TrueNAS test build

Build the test image from this checkout with `docker build -t upload-assistant:truenas-animez-test .`. In a test container, mount your UA state directory at `/state` and the release at the usual content mount. For unmodified screenshots, use `frame_overlay: False` in the UA configuration.

1. Put your AnimeZ cookie export at `/state/data/cookies/ANIMEZ.txt` and set `TRACKERS["ANIMEZ"]["announce_url"]` to your personal AnimeZ announce in the UA config.
2. Use the member form inspector to get the field values and manually review the AnimeZ listing for duplicates. Save the reviewed release to `/state/data/animez-upload.json`. The example values below are illustrative. Replace them with the values from the actual form.

   ```json
   {
     "release": "Example.S01E03.1080p.mkv",
     "duplicates_checked": true,
     "selection": {
       "anime_id": 42,
       "mal_id": 123,
       "title": "Example Show",
       "year": 2026,
       "format_name": "TV",
       "episodes": "03"
     },
     "fields": {
       "resolution": "1080p",
       "rip_type": "WEB-DL",
       "collection_type": "single",
       "languages": [80],
       "subtitles": [45],
       "description": "Release notes and group credit"
     }
   }
   ```

   Use the exact source file or directory basename for `release`. Use the internal AnimeZ ID and the matching MAL ID. If the form sends episode range values separately, set `episode_start` and `episode_end` in `fields` as appropriate. The tracker uploads six to nine validated main screenshots, so configure at least six.
3. Select **AnimeZ** in the WebUI or pass `--trackers ANIMEZ` to the UA container. For a dry run, also pass `--debug`; AnimeZ prepares the release locally. Remove `--debug` to run the real upload through the normal UA confirmation and upload flow.

The TrueNAS test build uses the duplicate review recorded in the release profile. For publication failures, UA shows the failed step, HTTP status when available, and the draft ID when known. Inspect the draft before retrying after an ambiguous response. A successful upload hands the verified site torrent to the configured UA torrent client.
