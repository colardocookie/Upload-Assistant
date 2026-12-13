# AnimeZ offline review

Run these commands from the Upload Assistant checkout with its Python environment active. They read local files only. There is no registered ANIMEZ tracker, login, duplicate search, upload, or torrent client call.

## Prepare a manual review

Select a record on AnimeZ yourself. Use its internal anime ID, associated MyAnimeList ID, title, year and format. Example with fictional IDs and a completed UA job under the state directory:

```sh
python -m src.trackers.animez prepare tmp/example --anime-id 42 --mal-id 123 --title "Example Show" --year 2026 --format TV --episodes 01-12
```

For a single episode, omit `--episodes` if UA already knows the number. For a pack, use an inclusive range within one season or cour. For movies, use `--format MOVIE` without episode numbers. The MAL ID must match the job. The internal AnimeZ ID and release coverage still need human confirmation.

The JSON preview lists a suggested name, UA technical fields, the base torrent and up to nine distinct captures from the job's main screenshot manifest. Screenshot names are relative to the job's `screenshots` folder. A null subtitle field means unknown. Check the full English MediaInfo report for completeness and personal paths before sharing. Only the section headings are checked automatically.

The preview supports video files in private v1 torrents, progressive 480p through 2160p at the listed site resolutions, and six to nine PNG/JPEG screenshots at source dimensions under 20 MB each. Disc structures, printed media, standalone specials without episode numbers and mixed extras need separate review. The local 16 MiB torrent limit is a tool limit. The managed base torrent is a comparison reference and may contain a placeholder announce. **Do not upload or seed the UA base.**

Before manually submitting anything, confirm rights, current site rules, existing releases, airing status, sequence and batch completeness, original audio, subtitle handling, screenshot content, release group, title and technical selections. The preview does not certify site acceptance.

## Compare the downloaded torrent

Keep the original AnimeZ download private. Use the base path from the preview, relative to the release directory.

```sh
python -m src.trackers.animez verify tmp/example/BASE.torrent downloaded.torrent
```

If available, supply `--source` with the exact source tag and `--expected-hash` with the site's 40-character v1 info hash. Without them the tool checks for a nonempty source and reports the resulting hash. It cannot establish site provenance, account ownership or publication status. It compares torrent metadata, without reading the actual media or modifying either torrent.

The comparison permits changes to source and entropy. Other info fields, including ordered paths, lengths and pieces, must match. It conservatively requires canonical encoding and a single HTTPS announce on animez.to or a subdomain, without extra trackers or web seeds. If verification fails, review the original download and job selection before proceeding.

## Evidence and open questions

The [upload rules](https://animez.to/rules/upload-rules) mention a bot source tag via `/masters`. The [guide](https://animez.to/guides/how-to-create-and-upload-torrent) does not establish the full endpoint, authentication, response schema or entropy handling for this implementation. A [community uploader](https://github.com/jhnnr/zbrr/blob/fee8aa6b4d94eb169c8d7afa7ae218793d8f7d4b/src/animez_client.rs) uses forms and a final download. Its [rules mirror](https://github.com/jhnnr/zbrr/blob/fee8aa6b4d94eb169c8d7afa7ae218793d8f7d4b/UPLOAD_RULES.md) informed the local checks. Confirm the supported draft, image, publish and reconciliation workflow before enabling automation.
