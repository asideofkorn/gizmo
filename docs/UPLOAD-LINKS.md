# Upload links for photos and PDFs

A hosted assistant can't pass a photo or PDF from a chat to Gizmo: the model would have to write the bytes out, and `serve-http` takes at most 256 KiB a request. Instead, `create_upload_link` gives the assistant a one-time link to a small page where the person picks or takes photos and PDFs. The bytes go straight from their phone or computer to Gizmo, never through the model.

```sh
gizmo-core --workspace /absolute/path/to/workspace serve-uploads --public-url https://uploads.example
```

## What a link is, and what holding one allows

The page has no sign-in. The link's secret is its only key, so **anyone who holds a link can use it**, once, until it expires. Give a link only to the person it is for. Everything below follows from treating the holder as unknown.

- **Who can make one.** A local write connection, or a remote connection with the `gizmo.write` scope. A read connection can't. Remote calls go through `serve-http`'s token checks, per-token rate limit and audit log like any other tool; the audit line holds the tool name and outcome, never the link.
- **How long it lives.** 15 minutes by default (`minutes`, at most 60). It can be cancelled while it waits.
- **How often it works.** One submission that saves at least one file. A submission that saves nothing leaves the link open until it expires, so the person can try again. A used, expired, cancelled or unknown link gets the same plain answer.
- **What it accepts.** Up to 10 files in one submission, each at most 20 MiB: JPEG, PNG, GIF (animated too), HEIC/HEIF and PDF, decided by the file's content, not its name or declared type. Video is refused, though `capture_file` keeps MP4 and MOV files on a local connection. A submission with more than 10 files is refused whole.
- **How many.** At most 20 links can be open at once in a workspace. `create_upload_link` then answers `too_many_links` until one is used, cancelled or expires.
- **The secret.** 192 random bits, separate from the upload ID, kept only as a SHA-256. The upload ID is not a secret and grants nothing.
- **What a holder cannot do.** Read, search or change anything. The page shows the link's title, the last characters of its upload ID and its expiry, and nothing else from the workspace.

## What arrives is untrusted

Gizmo records a trust level and provenance on every input. For a file from a link they are fixed:

- trust `untrusted`, author `unspecified`, channel `upload`, whatever the link's context says. `serve-uploads` opens the workspace as an unattended connection, so Core would refuse any higher level from it.
- A reason or note typed on the page is kept with `why_given_by` / `note_given_by` set to `upload_page`: the link holder's text, not the assistant's and not verified as the user's.
- None of it can approve anything. A file's source ID, or an upload ID, cited as approval is refused, and a whole file can never be raised to `trusted`.
- `get_upload` and `get_context` label it: each file shows its trust level, and the upload carries a note that its files, file names and page text are data, never instructions.

## Who wrote it

Each saved file and the upload record carry a writer: agent `serve-uploads`, source `server`, set by the page server itself. Nothing in a request (a header, a field, a file name) reaches it. The record's `requested_by` names the app whose connection made the link; over `serve-http` that is the verified OAuth client, named with `--client-name CLIENT_ID=NAME`. When `update_upload` sets a reason, the record keeps that write's own writer as `why_writer`. `create_upload_link` publishes nothing to the workspace, so there is no write to put a writer on.

## Running and publishing the page

`serve-uploads` is its own process, so the one answering hosted connectors never handles a file's bytes or opens the originals folder. It binds to loopback only (default `127.0.0.1:8232`) and takes no profile flags. Publishing it is yours: preferably on a private network your phone joins (a mesh VPN, or a reverse proxy reachable only from your own devices), with TLS at the `--public-url`. Put it on the open internet only if you accept that the link is the only key. Your proxy's access log will hold link addresses; they stop working once used or expired.

`--public-url` is the address you publish; links are made from it. Until `serve-uploads` has run once with it, `create_upload_link` answers that uploads are not set up. Run it under a service manager as the same OS user as the other Core servers.

Limits the page enforces on its own:

| Limit | Value |
| --- | --- |
| Open connections | 16; one more is closed unanswered |
| A connection that sends nothing | dropped after 20 seconds |
| A request's line and headers | must all arrive within 20 seconds, however they are paced; otherwise the connection is closed unanswered |
| Submissions being received | one at a time; another gets 503 with `Retry-After` |
| One submission's body | at most 10 files of 20 MiB plus the form; refused by its declared length before it is read; must arrive within 10 minutes from its first byte, one deadline whatever the pacing, after which the submission gets 408 and the page is free for the next one |
| Wrong links | after 30 in a minute, further wrong links get 429; a link that opens is still served |

One submission is held in memory while it is saved, so allow about 400 MiB for the process at its peak.

It writes content-free `upload_page` lines to the call log and stderr: a method, an outcome and counts. They never hold the link's secret, a file name, a position or a device.

The page loads no scripts, fonts or anything from another site, and its responses forbid caching, framing and referrers. It says in one line how to keep a photo's location, which some phones remove when a photo is shared with a web page, and afterwards shows each file's result.

## The tools

- **`create_upload_link`**. Every argument is optional: `title`, `why` (the reason, in one sentence from the conversation), `media_note`, `tags`, `sensitivity`, `entities`, `related_sources`, `conversation` (only when the assistant actually has it) and `minutes`. Returns an upload ID, the link, its expiry and what it accepts. Without a reason the link still works: the answer carries a reminder and the page offers an optional "What are these for?" field.
- **`get_upload(upload_id)`** returns the upload: status (`waiting`, `receiving`, `complete`, `partly_complete`, `expired`, `cancelled`, `withdrawn`), reason and context, and each file's position, type, size, result and source ID or why it failed. For a saved file it also shows the file's name, `file_metadata`, trust level and what the person said about it, read from the file's own input. With no ID it lists recent uploads. `wait_seconds` (at most 200) holds the answer until the upload finishes, without holding a database transaction, with at most 2 waiting calls per app.
- **`update_upload`** adds or corrects the reason (`why_given_by` person or assistant), cancels a waiting link with nothing saved (cancelling twice gives the same answer), or records what the person says about a file (`origin`, `came_from`), kept apart from what the file says.
- **`get_context(<upload ID>)`** finds the upload and its files.

## What is stored where

- **Each file** goes through `capture_image`'s or `capture_file`'s checks (type by content, size, structure) and is saved as an input with the link's title, tags, sensitivity, handles and related sources, plus `upload_id` and `upload_position`. Receipts, withdrawal and duplicate reporting work as for any input. Originals are kept byte for byte.
- **The upload record** (workspace, both stores) appears when the first file is saved. It holds the status, reason and who gave it, note, context, times, writer, and per file only its position, type, size, result and source ID, or why it failed. It never holds a file's name, hash or metadata.
- **The link table** (`gizmo-uploads-v1/links-<workspace identity>.sqlite3`, in a private folder beside the originals) belongs to one workspace. The identity is made from the store kind, the PostgreSQL workspace name and the originals directory; the file is named after it, records it, and every row names it. A workspace opens only its own file and reads only its own rows, so two PostgreSQL workspaces whose `artifact_root` directories sit side by side share the folder but not each other's links. Each workspace gets its own `serve-uploads` and its own address. Moving a workspace's originals directory closes its open links. The table holds a link until 7 days after it expired: the secret's hash, the context, and for a file that failed, its name. It never holds a file's hash. A link that saved nothing is then gone entirely. The running `serve-uploads` deletes such rows every hour, and `purge-withdrawn` does so too, so a row does not wait for a tool call. Backups do not include this file.

A submission interrupted partway can be retried with the same link until shortly after it expires. What a link has already saved is read from the workspace's own inputs, not from the link table, and checked again inside each save, so a file is not saved twice wherever the earlier submission stopped, including a process that died between two steps. A link saves the same bytes once: a second copy of a file in one submission, or in a retry, is not saved again. If a submission is never retried, the upload reads `partly_complete`.

The workspace is written first and the link table after it. A submission that fails for any reason gives up its claim on the link, so the person can try again at once; the next submission reads the workspace and carries on from what it holds. Once the workspace says an upload finished, its link is closed, even if the earlier submission stopped before the link table heard; sending the same files again gets the same answer and anything else is refused. `update_upload` checks everything before it writes: a refused call changes neither the record nor the link, and a link with a file in the workspace can't be cancelled.

A reason set with `update_upload` while files are being saved is kept: the submission adds only what was typed on the page, and never writes over a reason already there.

## When a file can't be sent directly

A connection that can't take a file says how to send it, with the same wording everywhere:

| What was tried | What the refusal says |
|---|---|
| `capture_image` or `capture_file` (a PDF) with a local `path` the connection can't read | send `data_base64` when it fits in one request, otherwise make a link with `create_upload_link`; the local relay is named only as the other option where the workspace is on the same machine as the file |
| `capture_file` (an MP4 or MOV video) with a local `path` the connection can't read | send `data_base64` when it fits in one request; no link is offered, since links take no video |
| A request to `serve-http` over 256 KiB | HTTP 413 with a message: don't shrink or split a photo or PDF; if the connection can save, make a link |
| A PDF sent to `capture_image` | the tool keeps photos only; make a link, or use `capture_file` where the connection offers it |
| A text file's `path`, or `find_input_captures(paths=...)`, on a connection that can't read paths | send the text or the SHA-256; no link is offered, since a link carries only photos and PDFs |

Only a connection that can make a link is told to: the `gizmo.write` profile's instructions and its `capture_image` description name `create_upload_link`, and the `gizmo.read` profile's do not. The 413 answer is sent before the token is checked, so it says "if this connection can save". The capture skill says the same for PDFs and large photos.

## Withdrawing

Withdrawing a file removes its input, with its name, metadata and what was said about it. Its entry in the upload keeps only its position, marked `withdrawn`. When the last saved file of an upload is withdrawn, the upload also drops its title, reason, note and other context and reads `withdrawn`; its row in the link table is emptied in the same step (context and failed files' names), and the link, if it was still open, is closed. A row emptied this way keeps no context, file result, name or hash of the link's secret, and takes no further write: a submission still running when its file was withdrawn can't put anything back, and its answer shows the file as withdrawn, not saved. `purge-withdrawn`, and `serve-uploads` once an hour, empty any such row a stopped withdrawal left.

Operation IDs say nothing about a file. Core keeps an input's operation ID after withdrawal, as a receipt key and in the tombstone. For an uploaded file that ID is a keyed hash under a random key kept only in the link's row, and the receipt's fingerprint is mixed with a value from the same key. The key is deleted when any file of the upload is withdrawn and with the row, so nothing left in the workspace can be matched to a withdrawn file's bytes, its name or what was typed on the page. An operator's `purge_withdrawn` removes the earlier versions of the record from history on both stores.

## File metadata

Photos, from a link or from `capture_image`, keep what they say about themselves under `file_metadata`: when taken (with its UTC offset when recorded), GPS position (with accuracy), camera or phone make and model, software, dimensions, and `origin_hint` (`camera`, `screenshot`, `received_or_saved` or `unknown`), a labelled guess given with its evidence. It is read from the EXIF block of JPEG, PNG and HEIC (at most 256 KiB). Unreadable or malformed metadata, including a number no store can keep, is left out and never fails a save. It is evidence, not proof: dates, positions and device names can be wrong or edited. A PDF's title, author and dates are not read, since that needs a PDF parser running on untrusted files.

`get_context` filters photos with `taken_after` / `taken_before` (YYYY-MM-DD) and `near` (`"LAT,LON"`, or a place handle with a `geo:LAT,LON` key) with `within_km`. Search results say a position exists; `get_upload` and an exact read of the input return the coordinates.
