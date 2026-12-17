# Gizmo

Gizmo gives AI agents a durable memory they can share across apps and sessions. It runs locally and speaks MCP, so Claude, ChatGPT/Codex and other clients read and write the same workspace. It keeps what you said in your own words, the people, places and things it is about, your commitments and decisions, and the evidence behind each fact. That way the next agent can carry on without reconstructing everything from a conversation.

**Status:** `0.9.0.dev8`, pre-release. Licensed under [Apache-2.0](LICENSE). This repository is where Gizmo is developed. It holds code and fictional test data only. Workspaces, credentials and private evaluation data live outside it.

## What it does

| Area | What agents can do | Limits today |
| --- | --- | --- |
| Capture | Save what the user said verbatim (`capture_input`), whole files, PDFs and images with their originals, and interpreted facts linked to the people and places they concern (`capture_observation`). Every save records when it was saved and by which app. [skills/capture/SKILL.md](skills/capture/SKILL.md) says how agents copy a source exactly. | Agents decide what to save. A conversation no agent saved is a coverage gap. |
| People, places and things | Resolve or create handles (`resolve_entity`, `capture_entity`), flag possible duplicates and merge them only when the user confirms. | No automatic merges; merge undo is not implemented. |
| Commitments and decisions | Tasks with priority, due dates and status (`capture_task`, `list_tasks`), decisions and feedback with their sources. | No goals or workstreams yet. |
| Domains | Inventory (add, capture, move, lend and more; a report that fits no item yet is kept as a pending observation) and a recipe catalog with ratings and cooking history; agents preview changes and apply them once the user confirms. | Domain rules ship with Core today. |
| Knowledge evolution | Source-bound claims, nominated domain changes, versioned contracts, and leased workers that extract, reconcile, repair and draft. Promotion needs separate review; workers cannot promote. See [docs/EVOLUTION.md](docs/EVOLUTION.md). | Schema validation is not semantic verification. |
| Reference-first work | A separate SQLite profile (`gizmo-context`) that keeps source references and short cited findings instead of copies. See [docs/REFERENCE-FIRST.md](docs/REFERENCE-FIRST.md). | Source checks are agent-reported. |

Every tool call is checked against the connection's permission level:

| Level | Flags | Adds |
| --- | --- | --- |
| Read | none | Discovery and reads |
| Write | `--write` | Saves, corrections, previews |
| Apply | `--write --apply` | Applying previews the user confirmed (for example a catalog add) |
| Operator | `--write --execute` | Evolution review: approving domain changes, user corrections and repairs |
| Worker | `--evolution-worker-id ID` | Claiming and completing one kind of evolution job; nothing else |

## Quick start

Requires Python 3.12+. PostgreSQL 17 is the recommended store; the older Git-backed store still works for existing workspaces.

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install '.[postgres]'
```

Create a PostgreSQL workspace by following [POSTGRES.md](POSTGRES.md) (a private local cluster on a Unix socket, then `gizmo-core-postgres init`). Then connect a client in one of two ways.

**One app.** The app starts its own server over stdio:

```json
{
  "mcpServers": {
    "gizmo": {
      "command": "/absolute/path/to/.venv/bin/gizmo-core",
      "args": ["--workspace", "/absolute/path/to/workspace", "--write", "serve"]
    }
  }
}
```

**Several apps sharing one server.** Recommended. Run one server on a Unix socket inside an owner-only (0700) folder, and have each app launch the small standard-library relay:

```sh
gizmo-core --workspace /absolute/path/to/workspace --write --apply serve-socket --socket "$HOME/.gizmo/run/core.sock"
python3 /absolute/path/to/gizmo_relay.py --socket "$HOME/.gizmo/run/core.sock"   # what each app launches
```

The relay reconnects after a server restart and replays the app's handshake, so a deploy doesn't need app restarts. See [POSTGRES.md](POSTGRES.md#shared-local-server).

Start a session by asking the agent to call `discover`. The server's instructions tell agents how to save, cite and correct. Use a workspace directory outside this repository.

## Remote access

Hosted assistants (custom connectors in web, phone and voice apps) call MCP servers from the provider's cloud, so they can't reach stdio or the Unix socket. `serve-http` serves MCP Streamable HTTP for them at `/mcp`, protected by OAuth on every request:

```sh
gizmo-core --workspace /absolute/path/to/workspace serve-http \
  --resource-url https://gizmo.example/mcp --issuer https://auth.example \
  --owner-subject <your subject at the provider> --allowed-client <connector client ID>
```

That checks token signatures (the default). For a provider whose access tokens are opaque, add `--introspection-url https://auth.example/oauth2/introspect --introspection-credentials "$HOME/.gizmo/introspection.json"`.

- **What it exposes.** A token's scope picks an existing profile: `gizmo.read` the read profile, `gizmo.write` the `--write --apply` profile (save tools and `execute_operation` for previews the user confirmed). It never serves the operator review tools, work or evolution worker tools, the evolution write tools (`capture_claim`, `nominate_domain`, `enqueue_*`), `get_backend_identity` or `capture_file`, and it has no file roots: images arrive inline only, and with the 256 KiB request limit only images up to about 180 KB fit (the description says so); larger photos and PDFs go through [upload links](#upload-links-for-photos-and-pdfs). Its instructions and tool descriptions leave out the local advice to pass file paths, and file facts a local relay would attach (`gizmo/` keys in `_meta`) are dropped, since a remote client could forge them. Only POST is served; other methods get 405. Writes go through Core as they do locally, so a retry with the same operation ID has one effect. It serves any workspace the other subcommands serve, PostgreSQL included, and takes no profile flags.
- **Tokens.** Every request to `/mcp` needs a bearer token. A token counts only if its issuer is `--issuer`, its audience is `--resource-url`, it has an expiry that hasn't passed, its subject is `--owner-subject` and its client is one of the `--allowed-client`s. Otherwise the answer is 401 with a `WWW-Authenticate: Bearer` challenge naming the metadata URL. A valid token with neither scope gets 403. If the authorization server can't answer (unreachable, an error status or not a JSON object), the answer is 503 with `Retry-After`, not 401, so a connector retries instead of signing you out. Two ways to check tokens:
  - **Signature checks (the default).** For providers that issue signed JWT access tokens whose `aud` is the `--resource-url`. The token shapes tested are Okta custom authorization servers (`cid`, `scp`), Auth0 with an API audience (`azp`, `scope`) and RFC 9068 (`client_id`, `scope`); none has been tried against a live provider yet. Not supported as they stand: AWS Cognito access tokens carry no `aud`, and Microsoft Entra ID sets `aud` to the app's ID URI or ID, which would have to be the `--resource-url`. The server reads `jwks_uri` from the issuer's metadata (`/.well-known/oauth-authorization-server`, then `/.well-known/openid-configuration`), or from `--jwks-url`, and checks each token locally: no secret, and no call per token. Only RS256, RS384, RS512, ES256, ES384 and PS256 are accepted, never `none` or HMAC. The client comes from `client_id`, `cid` (Okta) or `azp` (Auth0, Entra); scopes from `scope` or `scp`. An unknown key ID refetches the keys at most once a minute, so rotation is picked up. The trade-off: a revoked token works until it expires, so keep access tokens short (5 to 15 minutes; connectors refresh them).
  - **Introspection (`--introspection-url`).** For providers whose access tokens are opaque, such as Keycloak in its default setup, the server asks the RFC 7662 endpoint about each token. The token must also be `active`, and `resource` counts as an audience. Accepted tokens are cached for at most 60 seconds and never past their expiry; rejections are never cached. Revocation takes effect within a minute. During an outage, a token already accepted is retried at most once a minute, so a retrying connector can't hammer the authorization server.
- **Metadata.** `/.well-known/oauth-protected-resource/mcp` returns the protected-resource metadata (RFC 9728) naming the resource and the authorization server. Every other path returns 404.
- **Limits.** Request bodies over 256 KiB get 413. Every accepted token gets 60 requests a minute. Signature checks need no other budget: a made-up token fails locally without a network call, so a flood can't lock you out. With introspection, tokens the server has never accepted share one budget of 30 introspection calls a minute, so made-up tokens can't flood the authorization server; past it they get 429 before any introspection. A token accepted before is re-checked once a minute outside that budget, so a flood can't lock out a token already in use. One limit remains there: during a flood, a token's first use (for example right after the connector refreshes it) can get 429 until the flood stops, because introspection needs a call for every new token. A body that isn't one JSON-RPC message gets 400, and a call to a tool the scope doesn't serve gets an error result that doesn't repeat the name.
- **Audit.** Each request writes one line to the call log (`event: remote_request`): time, client ID, a hash of the subject, method, tool name, outcome and duration. Never tokens, headers, arguments, unknown tool names or record content. A tool call answered with an error is logged as `tool_error`. A 401 or 403 also carries `reason`, one of `missing_token`, `malformed`, `bad_algorithm`, `unknown_key`, `bad_signature`, `expired`, `not_yet_valid`, `inactive`, `wrong_issuer`, `wrong_audience`, `wrong_subject`, `wrong_client` and `missing_scope`. With `--trusted-proxy-header X-Forwarded-For` (or whatever header your tunnel sets), lines carry the caller's address as `remote_addr`: the last entry of that header only, only on connections from this host, and no other header is read. Requests to any other path write `event: remote_other_path` with the HTTP method (never the path), capped at 60 a minute, with `other_left_out` on the next line. Remote failures still reach the problems log with their category and code location, but not their message, since Core's errors can repeat argument values. Lines for requests without a verified token are capped at 60 a minute, and those for a genuine token of the wrong subject or client have a separate cap of 60, so junk requests can't hide them; the next line written carries `unverified_left_out`, the count left out. Starting the server writes a `start` event, as the other subcommands do. `--audit-log FILE` also appends these lines to a file outside the workspace, set to `0640` whatever the umask, each with a random `line_id`, and with `start`, `stop` and a `heartbeat` a minute, for the watcher below. The server never rotates or rewrites it.
- **Credentials file.** Introspection only: JSON with `client_id` and `client_secret`. The server refuses to start if group or others can read or write it (`chmod 600`), and refuses the file without `--introspection-url`.
- **The operator's job.** The server binds to loopback only (default `127.0.0.1:8231`) and refuses any other address. Publishing it, TLS (a tunnel or reverse proxy on the same host that terminates TLS at the `--resource-url`), the OAuth provider and its clients, and isolating the process (its own OS user or database role, a service manager) are left to the operator. At runtime the server calls only the authorization server: its metadata and keys, or the introspection endpoint.

### Alerts on unexpected remote access

`gizmo-core-watch` reads the `--audit-log` file and tells you when something unexpected happens, through a command you choose. Run it as a **different OS user** from the server, so whoever controls the server process can't change the evidence. It refuses to run as the user that owns the audit log. It only reads: it never opens the workspace or contacts the server. It copies each line into its own `state_dir` (`audit-copy-YYYY-MM-DD.jsonl`, one file per UTC day), which must belong to the watcher's user with mode `700`.

1. Create a user for the watcher (for example `gizmo-watch`) and a group both users share (for example `gizmo-audit`). Make a folder owned by the server's user and that group, with mode `2750` (setgid, so the file inherits the group). Start `serve-http` with `--audit-log` naming `audit.jsonl` in that folder, and with `--trusted-proxy-header` if you set `expected_networks`.
2. As the watcher's user, write a JSON configuration. Every value is yours to choose; these are fictional examples:

   ```json
   {
     "audit_log": "/srv/gizmo-audit/audit.jsonl",
     "state_dir": "/home/example/watch/state",
     "alert_command": ["/home/example/watch/bin/notify-phone"],
     "expected_networks": ["192.0.2.0/24", "2001:db8::/32"],
     "tunnel_command": ["/home/example/watch/bin/show-tunnel-routes"],
     "close_command": null,
     "reads": {"count": 150, "minutes": 10},
     "withdrawals": {"count": 5, "minutes": 60},
     "rejections": {"count": 30, "minutes": 5}
   }
   ```

   Commands are lists run without a shell. `alert_command` gets each alert as JSON on stdin, plus `GIZMO_ALERT_KIND`, `GIZMO_ALERT_SEVERITY` and `GIZMO_ALERT_TEXT` in its environment. Point it at a script that pushes to whatever reaches your phone. Other settings and their defaults: `silence_minutes` 10, `tunnel_minutes` 5, `group_minutes` 15, `retry_attempts` 5, `retry_seconds` 60, `retry_later_minutes` 10, `command_timeout_seconds` 30, `poll_seconds` 2, `verify_minutes` 5, `keep_days` 90 (at most 36500), `day_megabytes` 64, `close_again_minutes` 60, and `close_on`, the alerts that run `close_command`. A setting it doesn't know is refused, so a misspelled one can't leave its check off.
3. Send a sample alert: `gizmo-core-watch --config watch.json test-alert`. It prints `{"delivered": true}` and exits 0, or exits 1 when the command failed.
4. Run `gizmo-core-watch --config watch.json run` under a service manager as the watcher's user. `run --once` does one pass for a scheduler; counts, grouped alerts and pending deliveries carry over between passes, and a failed delivery is retried by the next pass that is due. `summary --day YYYY-MM-DD` prints a day's counts from the copy.

It alerts immediately on:

- `token_wrong_identity`: a correctly signed, unexpired token for the wrong subject or client was refused.
- `unexpected_network`: an accepted token came from an address outside `expected_networks`. This needs `remote_addr` from `--trusted-proxy-header`.
- `caller_unknown`: `expected_networks` is set, but an accepted call has no usable address, so it can't be checked. The header may be missing from the server's setup, or the call may not have come through your proxy.
- `read_burst` and `withdrawal_burst`: more accepted reads or withdrawals (`withdraw_input`, `withdraw_record`) in the window than the limit. Lines count at the time they were written, so a backlog read after a pause isn't a burst.
- `rejection_flood`: more rejected requests in the window than the limit, counting lines left out of the log. Expired tokens don't count, and an expired token alone never alerts, since connectors refresh tokens routinely.
- `audit_log_stopped`, `audit_log_shrank` and `audit_log_rewritten`: the file got no line (not even a heartbeat) for `silence_minutes` while the server runs, got shorter, or was removed, replaced or changed in place. Time this computer spent asleep doesn't count as silence. Changes to the file alert even when the server is stopped, so expect one alert if you move or rotate it yourself. The file is then read again from its start. Lines already in the watcher's copy are skipped, and every other line is checked and copied as new, whatever time it claims. Lines older than `keep_days` are no longer in the copy, so they can alert again. Everything already read is compared at every pass while the file is under 4 MB; a larger one is compared in full every `verify_minutes` and after a restart, and its first and last 4 KB at every pass.
- `server_stopped`: the log says the server stopped, and no line followed for `silence_minutes`. A quick restart doesn't alert. A `stop` line can be forged by whoever controls the server's user, so a stop is never taken as a reason to stay silent.
- `audit_log_unreadable`: the watcher can't open the file, or it is a link, not a regular file, or one of the watcher's own, so it can't see anything. A log that goes missing is also reported when the watcher restarts or runs with `--once`; only a log it has never read stops it from starting.
- `audit_copy_full`: today's copy reached `day_megabytes`. More lines that day are checked but not kept, and that day's summary says it is incomplete.
- `audit_log_malformed`: the file gained lines the server never writes, such as broken JSON or a field of the wrong type. Usable fields of such a line are still checked. A full disk can also cut a line short.
- `tunnel_changed` and `tunnel_check_failed`: the output of `tunnel_command`, run every `tunnel_minutes`, differs from last time, or the command failed. Only a hash of the output is kept.

After each UTC day, a `daily_summary` reports accepted calls by client and tool, rejections by reason, and requests to other paths. If the watcher was off for several days, one message covers every missed day that had lines, up to `keep_days` back. Lines already in the file when the watcher first reads it are copied as history and raise no alerts.

Alerts and summaries say what happened: a kind, counts, a reason, a client ID and an address. They never include a token, an argument or a record, since the audit lines hold none. The first alert of a kind is sent at once. More of that kind within `group_minutes` go out as one grouped alert when the window ends, naming up to five different ones (such as each address). A failed delivery is retried every `retry_seconds`, up to `retry_attempts` times. After that it is kept, not dropped: undelivered alerts are combined into one message per kind, marked `Delayed`, which is tried every `retry_later_minutes` and as soon as any other delivery works. Every alert is kept in `alerts-YYYY-MM-DD.jsonl` and every delivery attempt, with its exit code, in `deliveries-YYYY-MM-DD.jsonl`. Like the copy, each of these files holds up to `day_megabytes`, and the newest `keep_days` of each kind stay. With `close_command` set (it is off by default), the watcher runs it on a `close_on` alert (by default `token_wrong_identity`, `unexpected_network` and `tunnel_changed`), at most once per `close_again_minutes`, and reports `endpoint_closed` or `endpoint_close_failed`. One that failed is tried again for the next such alert, at most once per pass, so a command that hangs can't hold up the other checks for long. Reopening the endpoint is up to you. The watcher blocks nothing: the server's own checks and limits stay as they are. The identity provider's own sign-in alerts are separate; turn those on at the provider.

### Upload links for photos and PDFs

A hosted assistant can't pass a photo or PDF from a chat to Gizmo: the model would have to write the bytes out, and `serve-http` takes at most 256 KiB a request. Instead, `create_upload_link` gives the assistant a one-time link to a small page where the person picks or takes photos and PDFs. The bytes go straight from their phone or computer to Gizmo, never through the model.

```sh
gizmo-core --workspace /absolute/path/to/workspace serve-uploads --public-url https://uploads.example
```

- **Running and publishing it.** `serve-uploads` is its own process, so the one answering hosted connectors never handles a file's bytes or opens the originals folder. It binds to loopback only (default `127.0.0.1:8232`). Publishing it is yours: preferably on a private network your phone joins (a mesh VPN, or a reverse proxy reachable only from your own devices), with TLS at the `--public-url`. The page has no sign-in of its own: the link's secret is its only key. Put it on the open internet only if you accept that. `--public-url` is the address you publish, and links are made from it. Until `serve-uploads` has run once with it, `create_upload_link` answers that uploads are not set up. Run it under a service manager as the same OS user as the other Core servers. It writes content-free `upload_page` lines (method, outcome, counts) to the call log and stderr: never the link's secret, a file name, a position or a device.
- **The link.** `create_upload_link` is on local write connections and the `gizmo.write` scope. Every argument is optional: `title`, `why` (the reason, in one sentence from the conversation), `media_note`, `tags`, `sensitivity`, `entities`, `related_sources`, `conversation` (only when the assistant actually has it) and `minutes` (default 15, at most 60). Core records the app itself. Over `serve-http` that is the verified OAuth client, named with `--client-name CLIENT_ID=NAME`. It returns an upload ID, the link, its expiry and what it accepts: up to 10 JPEG, PNG, HEIC/HEIF or PDF files of 20 MiB each, in one submission. Without a reason, the link still works: the answer carries a reminder, and the page offers an optional "What are these for?" field. The upload ID grants nothing. The link's secret is 192 random bits, separate from it, and only its SHA-256 is kept.
- **The page.** It shows the link's title, the last characters of the upload ID and the expiry, and lets the person choose files or take a photo and add a note. It says in one line how to keep a photo's location, which some phones remove when a photo is shared with a web page. Afterwards it shows each file's result, says which photos arrived with a date and a location, and says it is safe to close. It loads no scripts, fonts or anything from another site. Responses forbid caching, framing and referrers. A used, expired, cancelled or unknown link gets the same plain answer. Failed attempts are limited to 30 a minute. A submission that saved nothing leaves the link open until it expires, and a retried submission never saves a file twice.
- **What is saved.** Each file goes through `capture_image`'s or `capture_file`'s checks (type by content, 20 MiB, structure). It is saved through Core with the link's title, tags, sensitivity, handles and related sources, plus `upload_id` and `upload_position`, so receipts, withdrawal and duplicate reporting work as usual. Originals are kept byte for byte. Until a file is saved, a link is not a workspace record: it is kept in `gizmo-uploads-v1/` beside the originals folder, never appears in search or lists, and is deleted 7 days after it expires if nothing was saved. The first saved file makes it a permanent upload record. That record holds the status, reason (and who gave it), note, context, app, times, and each file's position, original name, type, size, result and source ID, or why it failed.
- **Reading it back.** `get_upload(upload_id)` returns the record; with no ID it lists recent uploads. `wait_seconds` (at most 200) holds the answer until the upload finishes, without holding a database transaction, with at most 2 waiting calls per app. A wait that ends first says the upload is still waiting. `update_upload` adds or corrects the reason (`why_given_by` person or assistant), cancels a waiting link, or records what the person says about a file (`origin`, `came_from`). What they say is kept apart from what the file says. `get_context(<upload ID>)` finds the record and its files. Withdrawing a file removes its metadata and marks its entry `withdrawn`.
- **File metadata.** Photos, from either route, keep what they say about themselves under `file_metadata`: when taken (with its UTC offset when recorded), GPS position (with accuracy), camera or phone make and model, software, dimensions, and `origin_hint` (`camera`, `screenshot`, `received_or_saved` or `unknown`). The hint is a labelled guess, given with its evidence. It is read from the EXIF block of JPEG, PNG and HEIC (at most 256 KiB, never the image data). Unreadable metadata is left out and never fails a save. It is evidence, not proof: dates, positions and device names can be wrong or edited. A PDF's title, author and dates are not read, since that needs a PDF parser running on untrusted files. `get_context` filters photos with `taken_after`/`taken_before` (YYYY-MM-DD) and `near` (`"LAT,LON"`, or a place handle with a `geo:LAT,LON` key) with `within_km`. Search results say a position exists. Only an exact read of the input returns the coordinates.

## Running it day to day

- **Workers.** [REPAIR.md](REPAIR.md) covers connecting proposer, reviewer and operator profiles. `tools/claude_coordinator.py` and `tools/claude_dispatch.py` run bounded, model-pinned Claude Code workers on a schedule, with no fallback model.
- **macOS service.** `ops/` holds the launch agents and `ops/install.sh`: the PostgreSQL cluster, the shared MCP server, the coordinator and nightly backups.
- **Health.** `tools/gizmo_report.py report` summarizes calls, errors, latency, worker runs and backups. Its Flow section shows how changes reach the live server. It covers deploys per day, and lead time from PR opened to merged to deployed. It also shows the review pass rate and the wait for a verdict, how long PRs wait for the owner, the rollback rate and time to restore, and the time from a problem's first occurrence to the deploy that fixed it. Lead times read the repository's pull requests with `gh`; `--no-github` skips that. Failed calls are kept as problems: the scrubbed message and the Core frame where they failed, never the arguments. `tools/gizmo_problems.py list` groups them, `brief <signature>` prints a fix brief for a coding agent, and `mark` records triage. Problems also come from failures that never pass through a tool call, each tagged with its `source`: server tracebacks and starts that never listened, failed or rolled-back deploys, failed reviews and refused merges, failed backups, failed coordinator runs and worker dispatches, and slow calls (a day's p95 more than twice the tool's 14-day median and at least 500 ms slower, on a day with 5 or more calls). They are read from the local logs, never from a Gizmo call, and kept apart from Core's failed calls, so they don't affect the deploy's rollback watch. Two blind spots remain: calls that succeed with a wrong or empty answer, and conversations where an agent should have saved something but never called Gizmo.
- **Deploys.** `tools/gizmo_deploy.py` ships each merge to `main` on its own. It builds the commit into its own release, smoke-tests it read-only, takes a verified backup, switches, restarts the shared server and checks that the new build answers. If anything fails it switches back. It then updates the installed app relay to the release's copy, if that copy starts; a rollback restores the previous release's relay. For 30 minutes afterwards it compares failed calls with the previous two weeks and rolls back on a new kind of internal error or three failed calls of new kinds. A schema change or a failed backup holds the deploy and notifies you. Merges that change nothing under `src/`, `tools/` or `pyproject.toml` aren't deployed (`--force` overrides), and each deploy keeps the newest 10 releases and 10 predeploy backups. `ops/install.sh deploy` installs it with a 15-minute backstop check; `--dry-run` builds and smoke-tests without switching.
- **Review and auto-merge.** `tools/gizmo_review.py` reviews pull requests labelled `agent-ready` that the owner opened from a branch of this repository. A pinned reviewer (Fable 5.2, medium effort, no fallback, 45 minutes and 80 turns) runs in its own throwaway clone and tries to break the change. Its shell runs in Claude Code's sandbox, with writes limited to that clone, no network and no reads in the home folder; its file tools are scoped to the clone, and its environment holds no credentials. Its verdict goes on the head commit as `review/adversarial` and in a PR comment. A PR merges and deploys on its own only when the review passed, the required checks passed and it touches none of the held paths (schema, `.github/`, `ops/`, the deploy, review and privacy tools, permission code, AGENTS.md, SECURITY.md, LICENSE). Held PRs, and PRs labelled `hold-for-owner`, are reviewed and wait for the owner. Feature PRs (branches under `feature/`) get 150 turns and 90 minutes of review with the same pin. At most 10 reviews a day; `automerge.disabled` in the local root stops everything. `ops/install.sh review` runs it every 15 minutes.
- **Fixer.** `tools/gizmo_fix.py` turns open problems into `agent-ready` pull requests with no one in the loop. Plain code picks the most frequent open or regressed problem that has no open PR and no recent attempt; problems marked expected, wontfix or fixed are never picked, and write conflicts the app retries are skipped until one reaches 20 occurrences in two weeks. A pinned fixer (Opus 5.5, medium effort, no fallback, 120 turns and 60 minutes) works in its own throwaway clone. Its shell runs in Claude Code's sandbox, with writes limited to that clone, no network and no credentials. It writes a failing test on fictional data, then the fix, and commits with `Fixes problem <signature>`, or reports that the failure is a correct refusal or that it can't fix it. The scheduler, not the fixer, publishes. It reads the commits in its own clone, checks them and runs the privacy check over the tree, the commit messages and the PR text. Then it pushes and opens the PR for the review gate. A PR that touches a held path is opened without the label, and you are notified. At most 8 fixer sessions a day; `automerge.disabled` stops it. `ops/install.sh fixer` runs it hourly, and `gizmo_fix.py run --no-publish` runs one session without pushing anything.
- **Feature builder.** `tools/gizmo_feature.py` builds feature requests the owner approved, where the fixer works from failures. A request is a workspace input of type `feature-request` that holds only the product specification, since it becomes a public pull request; plans and notes about the owner's own setup stay in other workspace records. Nothing is built until the owner runs `gizmo_feature.py approve <input ID>`, which reads the input through the `reader` profile, refuses anything but a full feature request, runs the privacy check over its text and pins it by SHA-256. Plain code picks the oldest approved request, and only while no feature PR is open. A pinned builder (Opus 5.5, medium effort, no fallback, 250 turns and 150 minutes) works in the fixer's sandbox and commits with `Builds feature <ID>`, or reports a partial build or why it couldn't build it. It may change held paths the feature needs, but never the gates themselves (the review, fix, feature, deploy and privacy tools, `.github/`, AGENTS.md, SECURITY.md, LICENSE). The scheduler checks and publishes as the fixer's does, labelled `agent-ready` for review and `hold-for-owner` so the owner merges it; `approve --auto-merge` drops the hold for a full build. Each session's commits are kept as patches in its ledger folder. A request is attempted once until approved again. At most 1 builder session a day, separate from the fixer's 8; `automerge.disabled` stops it. `ops/install.sh feature` runs it hourly, and `gizmo_feature.py run --no-publish` runs one session without pushing anything.
- **Decision judge (shadow mode).** `tools/gizmo_judge.py` predicts how the owner would answer questions that wait for them: open PRs without `agent-ready` or held by the gate, problems the fixer handed back, and new problems nobody has triaged yet (fix, expected or wontfix), asked before the fixer spends a session on them. The judge is pinned (Fable 5.2, medium effort, no fallback, 60 turns and 30 minutes) and at most 10 a day. It has no shell and no write tools: Read and Grep in a throwaway checkout, and the Gizmo read tools from the `reader` profile without `--write`. It can only read GitHub. It answers decide (with citations), ask or hold, and the answer only goes to `judge/predictions.jsonl`. `gizmo_judge.py report` compares predictions with what the owner actually did. See [docs/JUDGE.md](docs/JUDGE.md). `ops/install.sh judge` runs it hourly.
- **Upgrades.** Read every [CHANGELOG.md](CHANGELOG.md) entry between your build and the target, and back up first.

## Development

```sh
.venv/bin/python -m pip install '.[postgres]'   # reinstall after changing src/
.venv/bin/python run_tests.py                   # the full suite, on fictional data
python tools/privacy_check.py                   # what CI also runs
```

Tests run against the installed package, with real MCP and process boundaries, on temporary fictional workspaces. PostgreSQL tests run only when `GIZMO_TEST_PG_DSN` points at an isolated test database. Read [AGENTS.md](AGENTS.md) and [CONTRIBUTING.md](CONTRIBUTING.md) before changing anything.

| Path | Contents |
| --- | --- |
| `src/gizmo_core/runtime/` | Core: MCP gateway, stores, domains, evolution, workers, relay |
| `tests/`, `tests/development/` | Installed-package tests and the development suite |
| `tools/` | Coordinator, dispatcher, reports, problem triage, privacy check |
| `ops/` | macOS launch agents, install and backup scripts |
| `evals/` | Fictional evaluation harnesses and recorded results |
| `docs/` | Evolution and reference-first guides, and the decision judge design ([docs/JUDGE.md](docs/JUDGE.md)) |

[SECURITY.md](SECURITY.md) describes the trust boundaries: one operator per workspace, source content treated as evidence rather than instructions, and no network exposure without an authenticated transport.
