# Media: import, playback, export, withdrawal

Everything here stays on this computer, under the ignored runtime folder (`.runtime/`, or `MC_RUNTIME`).

## Limits

| Limit | Value | Where to change it |
|---|---|---|
| Upload size | 250 MiB per file, counted while the bytes arrive | `MAX_BYTES` in `api/media.py` |
| Source length | 120 seconds | `MAX_SECONDS` in `api/media.py` |
| One FFmpeg step | 120 seconds, then the clip fails | `TIMEOUT` in `api/media.py` |
| Jobs at the same time | 2, the rest wait in order | `WORKERS` in `api/jobs.py` |
| File types | `.mp4`, `.mov`, `.webm`, and the content must match | `api/routes_media.py`, `api/media.py` |

An upload must contain four full seconds after `start_ms`. It becomes a silent 1280x720, 30 fps, 120-frame BT.709 proxy
plus a thumbnail and three stills. The uploaded file name is used only for its extension; stored names are generated.
A failed import keeps its row and its reason, but its files are deleted. Import the file again to retry.

## Import and export errors

| Status | Code | Meaning |
|---|---|---|
| 403 | `rights_blocked` | `local_approved` was not exactly `true`, a shot was withdrawn, or a public export has a shot without public clearance |
| 409 | `not_approved` | the cut is not the approved current one, or the export was cancelled or has not finished |
| 413 | `too_large` | over the size limit |
| 415 | `unsupported_media` | wrong type, or an empty file |

Problems found after the upload (corrupt, too short, too long) end the job as `failed` with an `error_code` and a message.
If the app closes during a job, the next start marks it `failed` with `interrupted`.

Approval, rights and shot versions are checked when an export is queued, when it starts, just before it is marked done,
and on every download. Both formats also recompute each source file's checksum before using it.

## Approved real footage

Put the files and a `manifest.json` in one private folder **outside this repository**, then run:

```text
python scripts/prepare_demo.py --set all --source-dir "D:\private\approved-footage"
```

Blank format. Every ID of each requested set is required: C01 to C12 for `fest`, T01 to T12 for `theatre`, both for `all`.
Copy the entry once per ID. No other keys are accepted.

```json
{
  "version": 1,
  "clips": [
    {
      "file": "",
      "id": "C01",
      "start_ms": 0,
      "local_clearance": false,
      "ratings": {"clarity": null, "stability": null, "framing": null}
    }
  ]
}
```

- `file`: a plain `.mp4`, `.mov` or `.webm` file name inside that folder.
- `start_ms`: where the approved four seconds begin.
- `local_clearance`: change to `true` only when everyone in the shot has agreed to local review. The blank is refused.
- `ratings`: 1 to 5, given by a person who watched the shot. The blank is refused.

If an ID already holds a different real recording, the script stops and does not replace it. It also leaves real
recordings alone when run without `--source-dir`.

The ID decides the title and activity label a sample project gives the shot (C01 is the projector repair, and so on in
`fixtures/`), so check that each file really shows that activity.

Nothing is guessed from file names. Keep the consent register (purpose, approver, audience, retention date, withdrawal
contact) somewhere else; this app does not store it. Local clearance never implies external or public permission.

## Withdrawal

Turning off `rights.local` for a shot, in one project:

1. Marks the shot withdrawn, removes its labels, suggestion, ratings and note, clears the approval, and records the event.
2. Refuses its video, thumbnail and stills on the next request, and refuses every export that used it.
3. Stops its import, analysis and render jobs.
4. Deletes the stored upload, the proxy and stills, and every export file that contained it.

It cannot be switched back on. Import the shot again with fresh permission.

If Windows still has a file open after two seconds, it stays unreachable through the app and is deleted at the next start.

What needs a person:

- **Copies that already left the app.** A downloaded video or cut list, or a frame already sent to an AI provider,
  cannot be recalled. Find out who has them and ask for deletion.
- **A video already loaded in an open browser tab** may keep playing until the page refreshes.
- **Your original files** and the private `--source-dir` folder are never touched.
- **Other projects.** Each project has its own copy, so withdraw the shot in each one.
- **Prepared sample packs.** If the shot came from `--source-dir`, also delete its folder under
  `.runtime/samples/<fest or theatre>/<ID>/`. Until then a new sample project would contain it again.
- **Backups and disk recovery.** Files are deleted normally, not securely wiped.

Any other change to the decisions (labels, ratings, rights, order, priorities, cut) also cancels exports and closes their
downloads. Those finished files stay on disk, unreachable through the app, until a shot in them is withdrawn or the
runtime folder is deleted.
